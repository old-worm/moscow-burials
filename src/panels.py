from __future__ import annotations

from contextlib import suppress
import secrets
import threading
import time

from src import updates
from src.sharing_state import SharingStore, scan_sources
from src.sharing_transfer import TransferWorker


class Panels:
    def __init__(self, database, input_dir, endpoint=None, profile=None):
        self.database = database
        self.input_dir = input_dir
        self.endpoint = updates.FUNCTION_ENDPOINT if endpoint is None else endpoint
        self.profile = profile
        self.lock = threading.RLock()
        self.network_lock = threading.Lock()
        self.stopped = threading.Event()
        self.rescan = threading.Event()
        self.scan_cancel = threading.Event()
        self.available_version = None
        self.policy = None
        self.expires = 0
        self.store = None
        self.worker = None
        self.sources = None
        self.scan_for_import = False
        self.scan_deferred = False
        self.import_offer = None
        self.import_share_disabled = False
        self.last = (None, None)
        self.fixed = None
        self.tokens = {}
        self.dismissed = False

    def start(self):
        if self.endpoint:
            with suppress(Exception):
                threading.Thread(target=self._run, daemon=True, name="release-monitor").start()

    def _run(self):
        try:
            store = SharingStore(self.profile)
            last = store.last_panel()
            worker = TransferWorker(store, self.endpoint)
            with self.lock:
                if self.stopped.is_set():
                    return
                worker.start()
                self.store, self.last, self.worker = store, last, worker
            threading.Thread(target=self._scan_loop, daemon=True, name="import-history-monitor").start()
        except Exception:
            with self.lock:
                self.store = None
        while not self.stopped.is_set():
            self.refresh(periodic=True)
            self.stopped.wait(updates.CHECK_INTERVAL)

    def stop(self):
        self.stopped.set()
        self.rescan.set()
        with self.lock:
            self.scan_cancel.set()
            if self.worker:
                with suppress(Exception):
                    self.worker.stop()

    def _invalidate_offers(self):
        self.tokens = {k: v for k, v in self.tokens.items() if k[0] != "share"}
        self.import_offer = None

    def imports_changed(self):
        with self.lock:
            self.scan_cancel.set()
            self.sources = None
            self.scan_deferred = False
            self._invalidate_offers()
            self.rescan.set()

    def _scan_loop(self):
        retry_after_job = False
        previous = ()
        while True:
            self.rescan.wait(30 if retry_after_job else None)
            with self.lock:
                self.rescan.clear()
                if self.stopped.is_set():
                    return
                cancel = self.scan_cancel = threading.Event()
                enabled = self._fresh()
                for_import = self.scan_for_import
                self.scan_for_import = False
            retry_after_job = False
            deferred = False
            try:
                sources = ()
                if enabled:
                    if self.store.can_scan(for_import=for_import):
                        sources = scan_sources(self.database, self.input_dir, cancel, previous)
                    else:
                        retry_after_job = self.store.active_id() is not None
                        deferred = not retry_after_job
            except Exception:
                sources = ()
            with self.lock:
                if not cancel.is_set():
                    self.sources = sources
                    self.scan_deferred = deferred
                    if not deferred:
                        previous = sources

    def _fresh(self):
        return self.policy is not None and time.monotonic() < self.expires

    def refresh(self, periodic=False):
        with self.network_lock:
            try:
                release, policy = updates.read_control(self.endpoint)
                received = True
            except Exception:
                release, policy, received = None, None, False
            with self.lock:
                if self.stopped.is_set():
                    return
                if received:
                    self.available_version = release
                expired = not self._fresh()
                previous = self.policy
                self.policy = policy
                self.expires = time.monotonic() + updates.CHECK_INTERVAL
                if expired or not policy or policy != previous:
                    self._invalidate_offers()
                reset = False
                if policy and self.store:
                    try:
                        reset = self.store.apply_policy(policy)
                    except Exception:
                        self.policy = None
                        self._invalidate_offers()
                if self.policy and (reset or previous is None):
                    self.imports_changed()
                elif self.policy and periodic:
                    self.rescan.set()
                elif not self.policy:
                    self.scan_cancel.set()

    def _select(self, skipped):
        release = self.available_version
        try:
            if skipped and release and updates.version_parts(skipped) >= updates.version_parts(release):
                release = None
        except ValueError:
            pass
        update = ("update", release) if release else None
        if self.dismissed or self.stopped.is_set():
            return None, None
        if self.fixed and self.fixed[0] == "update":
            return (update if self.fixed == update else None), None
        candidate = None
        if self.store and self._fresh():
            if self.sources is None and self.last == ("update", release) and release:
                return None, None
            if self.sources:
                try:
                    candidate = self.store.choose(self.sources, self.policy)
                except Exception:
                    pass
        share = ("share", candidate.sha256, candidate.member, candidate.source_date, candidate.plots_seen) if candidate else None
        if self.fixed:
            return (share if self.fixed == share else None), candidate
        if update and (not share or self.last != ("update", release)):
            return update, None
        return share or update, candidate

    def _import_candidate(self):
        if self.stopped.is_set() or self.import_share_disabled or not self.store or not self._fresh():
            return None
        if self.scan_deferred:
            self.scan_for_import = True
            self.scan_deferred = False
            self.sources = None
            self.rescan.set()
        elif self.sources:
            return self.store.choose(self.sources, self.policy, from_import=True)
        return None

    def poll(self, skipped=None, *, imports=False):
        with self.lock:
            choice, selected = self._select(skipped)
            result = {}
            ttl = max(0, self.expires - time.monotonic())
            if choice:
                if choice not in self.tokens or self.tokens[choice][2] != selected:
                    self.tokens[choice] = (secrets.token_urlsafe(32), skipped, selected)
                token = self.tokens[choice][0]
                result = {"kind": choice[0], "version": choice[1] if choice[0] == "update" else None,
                          "token": token, "ttl": ttl if choice[0] == "share" else None}
            if imports:
                try:
                    candidate = self._import_candidate()
                except Exception:
                    candidate = None
                if candidate is None:
                    self.import_offer = None
                else:
                    if not self.import_offer or self.import_offer[0] != candidate:
                        self.import_offer = (candidate, secrets.token_urlsafe(32))
                    result["import_share"] = {"file_name": candidate.path.name, "sha256": candidate.sha256,
                                              "token": self.import_offer[1], "ttl": ttl}
                if self.sources is None and self.store and self._fresh() and not self.stopped.is_set():
                    result["imports_pending"] = True
            return result

    def _match(self, token):
        for offered, (issued, skipped, selected) in self.tokens.items():
            if token == issued:
                choice, candidate = self._select(skipped)
                if choice == offered and candidate == selected:
                    return choice, candidate
                break
        return None, None

    def action(self, action, token):
        if action == "share_import":
            with self.lock:
                if (self.stopped.is_set() or not self.import_offer
                        or self.import_offer[1] != token or not self._fresh()):
                    return False
            self.refresh()
            with self.lock:
                if self.stopped.is_set() or not self.import_offer or self.import_offer[1] != token:
                    return False
                return self._decide(action, self.import_offer[0])
        with self.lock:
            choice, candidate = self._match(token)
            if not choice:
                return False
            if action == "shown":
                if self.fixed is None:
                    self.fixed = choice
                    try:
                        if self.store:
                            self.store.record_panel(choice[0], self.available_version)
                    except Exception:
                        if choice[0] == "share":
                            self.dismissed = True
                            return False
                return True
            if self.fixed != choice:
                return False
            if choice[0] == "update" and action == "skip":
                self.dismissed = True
                return True
            if not candidate or action not in ("share", "decline"):
                return False
            if action == "decline":
                return self._decide(action, candidate)

        self.refresh()
        with self.lock:
            choice, candidate = self._match(token)
            if not choice or self.fixed != choice or not candidate:
                return False
            return self._decide(action, candidate)

    def _decide(self, action, candidate):
        try:
            if not self.store.decide(action, candidate, self.sources, self.policy):
                return False
            if action != "share_import":
                self.dismissed = True
            self._invalidate_offers()
            self.scan_cancel.set()
            if action != "decline":
                with suppress(Exception):
                    self.worker.wake()
            return True
        except Exception:
            if action == "share_import":
                self.import_offer = None
                self.import_share_disabled = True
            else:
                self.dismissed = True
            return False
