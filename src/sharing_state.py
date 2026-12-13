from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import secrets
import sqlite3
import stat
import sys
import time
from uuid import uuid4
import zipfile
import zlib

from src.importer import (
    SUPPORTED_SOURCE_EXTS, _find_zip_dataset_member, _is_xlsx_namelist, validate_source_file,
)
from src.sharing_archive import check_zip_directory
from src.sharing_policy import valid_original_name


ATTEMPT_LIMIT = 10
JOB_LIFETIME = 30 * 86400
LEASE_SECONDS = 120
VERIFICATION_POLL_LIMIT = 32
VERIFICATION_DELAYS = (60, 300, 900, 3600, 21600, 86400)
RETRY_DELAYS = (60, 300, 1800, 7200, 21600, 86400, 2 * 86400, 4 * 86400, 7 * 86400)


def profile_directory() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", ""))
        if not base.is_absolute():
            base = Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", ""))
        if not base.is_absolute():
            base = Path.home() / ".local" / "state"
    return base / "moscow-burials"


def _file_id(path: Path) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("regular file required")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class Source:
    path: Path
    input_dir: Path
    sha256: str
    member: str | None
    format: str
    source_date: str | None
    plots_seen: int
    imported_at: float
    file_id: tuple
    original_name: str | None = None
    original_format: str | None = None

    @property
    def size(self) -> int:
        return self.file_id[2]

    def current(self) -> bool:
        try:
            return (self.path.parent == self.input_dir
                    and self.input_dir.resolve(strict=True) == self.input_dir
                    and _file_id(self.path) == self.file_id)
        except (OSError, RuntimeError, ValueError):
            return False

    def dump(self) -> str:
        data = asdict(self)
        data.update(path=str(self.path), input_dir=str(self.input_dir))
        return json.dumps(data)

    @classmethod
    def load(cls, packed: str) -> Source:
        data = json.loads(packed)
        data.update(path=Path(data["path"]), input_dir=Path(data["input_dir"]),
                    file_id=tuple(data["file_id"]))
        return cls(**data)


def _identify_contents(path, history, stopped):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        magic = stream.read(4)
        digest.update(magic)
        while True:
            if stopped is not None and stopped.is_set():
                return None
            chunk = stream.read(256 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    sha = digest.hexdigest()
    if sha not in history:
        return None
    member = None
    if magic.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        with path.open("rb") as stream:
            check_zip_directory(stream)
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if not _is_xlsx_namelist(names):
                member = _find_zip_dataset_member(archive)
                if (not member or names.count(member) != 1
                        or PureWindowsPath(member).anchor
                        or ".." in PureWindowsPath(member).parts):
                    return None
    return sha, member, validate_source_file(path)


def _identify(path, known_sizes, history, stopped, cached):
    identity = _file_id(path)
    if identity[2] not in known_sizes:
        return None
    if cached is not None and cached.file_id == identity:
        sha, member, fmt = cached.sha256, cached.member, cached.format
    else:
        contents = _identify_contents(path, history, stopped)
        if contents is None:
            return None
        sha, member, fmt = contents
    row = history.get(sha)
    if row is None or row["file_size"] != identity[2] or type(row["plots_seen"]) is not int:
        return None
    if not isinstance(row["imported_at"], str):
        return None
    imported = datetime.fromisoformat(row["imported_at"].replace("Z", "+00:00"))
    if imported.tzinfo is None:
        return None
    source_date = row["source_date"]
    try:
        if date.fromisoformat(source_date).isoformat() != source_date:
            source_date = None
    except (ValueError, TypeError):
        source_date = None
    original_fmt = row["original_format"]
    if original_fmt not in (fmt, fmt + ".gz", fmt + ".zip"):
        original_fmt = None
    name = row["original_name"]
    item = Source(path, path.parent, sha, member, fmt, source_date,
                  row["plots_seen"], imported.timestamp(), identity,
                  name if original_fmt and valid_original_name(name) else None, original_fmt)
    return item if item.current() else None


def scan_sources(db_path, input_dir, stopped=None, previous=()) -> tuple[Source, ...]:
    directory = Path(input_dir)
    database = Path(db_path)
    if not database.is_file() or directory.is_symlink() or not directory.is_dir():
        return ()
    directory = directory.resolve(strict=True)
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        has_origins = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='input_origins'"
        ).fetchone()
        fields = "original_name, original_format" if has_origins else "NULL AS original_name, NULL AS original_format"
        join = "LEFT JOIN input_origins USING (sha256)" if has_origins else ""
        rows = conn.execute(f"""
            SELECT sha256, file_size, source_date, plots_seen, imported_at, {fields}
            FROM import_history {join} WHERE plots_seen > 0
        """)
        history = {row["sha256"]: row for row in rows}
    if not history:
        return ()
    sizes = {row["file_size"] for row in history.values()}
    sources = {}
    cached = {item.path: item for item in previous}
    for path in sorted(directory.iterdir()):
        if stopped is not None and stopped.is_set():
            return ()
        if path.name.startswith(".") or path.suffix.lower() not in SUPPORTED_SOURCE_EXTS:
            continue
        try:
            source = _identify(path, sizes, history, stopped, cached.get(path))
        except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error):
            continue
        if source is not None:
            sources.setdefault(source.sha256, source)
    return tuple(sources.values())


@dataclass(frozen=True)
class Job:
    id: str
    credential: str
    source: Source
    attempts: int
    created: float
    data: dict


_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY CHECK(id=1),
    declined INTEGER NOT NULL DEFAULT 0,
    reset_number INTEGER NOT NULL DEFAULT 0,
    max_date TEXT, max_plots INTEGER, cutoff REAL,
    last_panel TEXT, panel_version TEXT
);
INSERT OR IGNORE INTO decisions(id) VALUES(1);
CREATE TABLE IF NOT EXISTS author_progress (
    id INTEGER PRIMARY KEY CHECK(id=1),
    source_date TEXT NOT NULL, plots_seen INTEGER NOT NULL, date_at_consent TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS considered (sha TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, credential TEXT NOT NULL, sha TEXT NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL, created REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    next_try REAL NOT NULL DEFAULT 0, owner TEXT, lease_until REAL NOT NULL DEFAULT 0,
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON jobs(status) WHERE status='active';
CREATE INDEX IF NOT EXISTS job_sha ON jobs(sha);
"""


class SharingStore:
    def __init__(self, directory: Path | None = None, *, clock=time.time):
        self.directory = Path(directory) if directory is not None else profile_directory()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._path = self.directory / "sharing.sqlite3"
        self._clock = clock
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Profile database must be a regular file")
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(sqlite3.connect(self._path, timeout=2)) as conn:
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")

    @contextmanager
    def _transaction(self, write=False):
        with closing(sqlite3.connect(self._path, timeout=2, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()

    @staticmethod
    def _observe_author(conn, policy):
        day, plots = policy["source_date"], policy["plots_seen"]
        conn.execute("""
            INSERT OR IGNORE INTO author_progress(id,source_date,plots_seen,date_at_consent)
            VALUES(1,?,?,?)
        """, (day, plots, day))
        conn.execute("""
            UPDATE author_progress SET source_date=?, plots_seen=? WHERE source_date < ?
        """, (day, plots, day))

    def apply_policy(self, policy) -> bool:
        with self._transaction(True) as conn:
            self._observe_author(conn, policy)
            return self._reset(conn, policy.get("reset_decisions"))

    @staticmethod
    def _reset(conn, number) -> bool:
        if type(number) is not int or not 0 < number <= 2**63 - 1:
            return False
        changed = conn.execute("""
            UPDATE decisions SET reset_number=?, declined=0, max_date=NULL,
                max_plots=NULL, cutoff=NULL WHERE reset_number < ?
        """, (number, number)).rowcount
        if changed:
            conn.execute("DELETE FROM considered")
        return bool(changed)

    def reset(self, number) -> bool:
        with self._transaction(True) as conn:
            return self._reset(conn, number)

    def can_scan(self, *, for_import=False) -> bool:
        with self._transaction() as conn:
            return bool(conn.execute("""
                SELECT (? OR NOT declined) AND NOT EXISTS(SELECT 1 FROM jobs WHERE status='active')
                FROM decisions
            """, (for_import,)).fetchone()[0])

    @staticmethod
    def _reconsider_threshold(conn, policy):
        author = conn.execute("SELECT * FROM author_progress").fetchone()
        day = policy["source_date"]
        if not author or day < author["source_date"] or day <= author["date_at_consent"]:
            return None
        if day == author["source_date"]:
            return max(author["plots_seen"], policy["plots_seen"])
        return policy["plots_seen"]

    @staticmethod
    def _choose(conn, sources, policy, *, from_import=False):
        rule = conn.execute("SELECT * FROM decisions").fetchone()
        if (not policy or bool(rule["declined"]) != from_import
                or conn.execute("SELECT 1 FROM jobs WHERE status='active'").fetchone()):
            return None
        cutoff = rule["cutoff"]
        review_plots = SharingStore._reconsider_threshold(conn, policy) if cutoff is not None else None
        considered = {r[0] for r in conn.execute("SELECT sha FROM considered")}
        excluded = {r[0] for r in conn.execute("""
            SELECT sha FROM jobs WHERE status IN ('accepted','exhausted') OR ?
        """, (review_plots is not None,))}
        best = None
        for item in sources:
            if item.sha256 in excluded:
                continue
            date = item.source_date or ""
            previous = cutoff is not None and (
                item.sha256 in considered or item.imported_at <= cutoff
                or (date <= (rule["max_date"] or "") and item.plots_seen <= rule["max_plots"]))
            plots = review_plots if previous else policy["plots_seen"]
            if plots is None or (date <= policy["source_date"] and item.plots_seen <= plots):
                continue
            if best is None or (item.plots_seen, date, item.sha256) > (
                    best.plots_seen, best.source_date or "", best.sha256):
                best = item
        return best

    def choose(self, sources, policy, *, from_import=False) -> Source | None:
        with self._transaction() as conn:
            return self._choose(conn, (item for item in sources if item.current()), policy,
                                from_import=from_import)

    def decide(self, action, selected, sources, policy) -> bool:
        if action not in ("decline", "share", "share_import") or selected is None:
            return False
        with self._transaction(True) as conn:
            available = [item for item in sources if item.current()]
            if self._choose(conn, available, policy, from_import=action == "share_import") != selected:
                return False
            if action == "decline":
                conn.execute("UPDATE decisions SET declined=1")
                return True
            self._observe_author(conn, policy)
            conn.execute("UPDATE author_progress SET date_at_consent=source_date")
            created = self._clock()
            latest = max((item.source_date or "" for item in available), default="")
            plots = max(item.plots_seen for item in available)
            conn.execute("""
                UPDATE decisions SET max_date=MAX(COALESCE(max_date,''),?),
                    max_plots=MAX(COALESCE(max_plots,0),?), cutoff=?
            """, (latest, plots, created))
            conn.executemany("INSERT OR IGNORE INTO considered VALUES (?)",
                             ((item.sha256,) for item in available))
            conn.execute("""
                INSERT INTO jobs(id,credential,sha,source,status,created)
                VALUES (?,?,?,?,'active',?)
            """, (uuid4().hex, secrets.token_urlsafe(32), selected.sha256,
                  selected.dump(), created))
            return True

    def last_panel(self):
        with self._transaction() as conn:
            return tuple(conn.execute("SELECT last_panel,panel_version FROM decisions").fetchone())

    def record_panel(self, kind, version):
        with self._transaction(True) as conn:
            conn.execute("UPDATE decisions SET last_panel=?,panel_version=?", (kind, version))

    def active_id(self) -> str | None:
        with self._transaction() as conn:
            row = conn.execute("SELECT id FROM jobs WHERE status='active'").fetchone()
            return row[0] if row else None

    def claim(self, owner: str) -> Job | None:
        now = self._clock()
        with self._transaction(True) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE status='active'").fetchone()
            if not row:
                return None
            if now >= row["created"] + JOB_LIFETIME:
                self._end(conn, row["id"], "exhausted")
                return None
            if row["lease_until"] > now:
                return None
            if row["next_try"] > now:
                return None
            data = json.loads(row["data"])
            attempts = row["attempts"]
            if attempts >= ATTEMPT_LIMIT and "verification_polls" not in data:
                if "payload" not in data:
                    self._end(conn, row["id"], "exhausted")
                    return None
                data["verification_polls"] = 0
            if "verification_polls" in data:
                polls = data["verification_polls"]
                if polls >= VERIFICATION_POLL_LIMIT:
                    self._end(conn, row["id"], "exhausted")
                    return None
                data["verification_polls"] = polls + 1
                delay = VERIFICATION_DELAYS[min(polls, len(VERIFICATION_DELAYS) - 1)]
            else:
                attempts += 1
                delay = VERIFICATION_DELAYS[0] if attempts == ATTEMPT_LIMIT else RETRY_DELAYS[attempts - 1]
            conn.execute("""
                UPDATE jobs SET attempts=?,next_try=?,owner=?,lease_until=?,data=? WHERE id=?
            """, (attempts, now + delay, owner, now + LEASE_SECONDS, json.dumps(data), row["id"]))
            return Job(row["id"], row["credential"], Source.load(row["source"]),
                       attempts, row["created"], data)

    def await_verification(self, job, owner, *, status_only=False):
        with self._transaction(True) as conn:
            row = self._owned(conn, job.id, owner)
            if not row:
                return False
            if "verification_polls" in job.data:
                return True
            data = dict(job.data, verification_polls=0)
            attempts = max(0, row["attempts"] - int(status_only))
            conn.execute("UPDATE jobs SET attempts=?,data=? WHERE id=?", (attempts, json.dumps(data), job.id))
        job.data.update(data)
        return True

    def resume_upload(self, job, owner):
        with self._transaction(True) as conn:
            row = self._owned(conn, job.id, owner)
            if not row:
                return None
            if row["attempts"] >= ATTEMPT_LIMIT:
                self._end(conn, job.id, "exhausted")
                return None
            data = dict(job.data)
            del data["verification_polls"]
            attempts = row["attempts"] + 1
            delay = VERIFICATION_DELAYS[0] if attempts == ATTEMPT_LIMIT else RETRY_DELAYS[attempts - 1]
            conn.execute("UPDATE jobs SET attempts=?,next_try=?,data=? WHERE id=?",
                         (attempts, self._clock() + delay, json.dumps(data), job.id))
        return Job(job.id, job.credential, job.source, attempts, job.created, data)

    def _owned(self, conn, job_id, owner):
        now = self._clock()
        return conn.execute("""
            SELECT * FROM jobs WHERE id=? AND owner=? AND status='active'
            AND lease_until > ? AND created > ?
        """, (job_id, owner, now, now - JOB_LIFETIME)).fetchone()

    def renew(self, job_id, owner) -> bool:
        with self._transaction(True) as conn:
            if not self._owned(conn, job_id, owner):
                return False
            conn.execute("UPDATE jobs SET lease_until=? WHERE id=?",
                         (self._clock() + LEASE_SECONDS, job_id))
            return True

    def checkpoint(self, job_id, owner, data: dict) -> bool:
        with self._transaction(True) as conn:
            if not self._owned(conn, job_id, owner):
                return False
            conn.execute("UPDATE jobs SET data=? WHERE id=?", (json.dumps(data), job_id))
            return True

    @staticmethod
    def _end(conn, job_id, status):
        conn.execute("""
            UPDATE jobs SET status=?, owner=NULL, lease_until=0, credential='',
                source='',data='{}' WHERE id=?
        """, (status, job_id))

    def finish(self, job_id, owner, status) -> bool:
        if status not in ("accepted", "rejected"):
            raise ValueError("invalid job outcome")
        with self._transaction(True) as conn:
            job = self._owned(conn, job_id, owner)
            if not job:
                return False
            if status == "rejected" and job["attempts"] >= ATTEMPT_LIMIT:
                status = "exhausted"
            self._end(conn, job_id, status)
            return True

    def defer(self, job_id, owner, delay=0) -> bool:
        with self._transaction(True) as conn:
            row = self._owned(conn, job_id, owner)
            if not row:
                return False
            data = json.loads(row["data"])
            if "verification_polls" not in data and row["attempts"] >= ATTEMPT_LIMIT and "payload" in data:
                data["verification_polls"] = 0
            if "verification_polls" in data:
                polls = data["verification_polls"]
                if polls >= VERIFICATION_POLL_LIMIT:
                    self._end(conn, job_id, "exhausted")
                    return True
                pause = VERIFICATION_DELAYS[min(polls, len(VERIFICATION_DELAYS) - 1)]
            elif row["attempts"] >= ATTEMPT_LIMIT:
                self._end(conn, job_id, "exhausted")
                return True
            else:
                pause = RETRY_DELAYS[row["attempts"] - 1]
            next_try = self._clock() + max(pause, delay)
            conn.execute("""
                UPDATE jobs SET owner=NULL, lease_until=0, next_try=?,data=? WHERE id=?
            """, (next_try, json.dumps(data), job_id))
            return True
