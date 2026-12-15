from __future__ import annotations

from contextlib import suppress
import json
import os
import re
import threading
from urllib.request import Request, urlopen

from src import __version__


RELEASES_URL = "https://api.github.com/repos/old-worm/moscow-burials/releases/latest"
CHECK_INTERVAL = 3600
MAX_RESPONSE = 1024 * 1024


def version_parts(tag) -> tuple[int, ...]:
    if not isinstance(tag, str) or not re.fullmatch(r"v?[0-9]{1,9}(\.[0-9]{1,9}){2}", tag):
        raise ValueError("Invalid version")
    return tuple(map(int, tag.lstrip("v").split(".")))


def read_latest(url=RELEASES_URL):
    """Возвращает номер новой стабильной версии с GitHub или None, если обновления нет."""
    request = Request(url, headers={"Accept": "application/vnd.github+json",
                                    "User-Agent": "moscow-burials/" + __version__})
    with urlopen(request, timeout=10) as response:
        body = response.read(MAX_RESPONSE + 1)
    if len(body) > MAX_RESPONSE:
        raise ValueError("Invalid release response")
    release = json.loads(body)
    if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
        return None
    try:
        latest = version_parts(release.get("tag_name"))
    except ValueError:
        return None
    return ".".join(map(str, latest)) if latest > version_parts(__version__) else None


class UpdateMonitor:
    """Раз в час проверяет в фоне, вышла ли новая стабильная версия."""

    def __init__(self, url=None):
        if url is None:
            disabled = (os.environ.get("MOSCOW_BURIALS_UPDATE_CHECK") == "0"
                        or os.environ.get("MOSCOW_BURIALS_FUNCTION_ENDPOINT") == "")  # отключение из 0.2.4
            url = "" if disabled else RELEASES_URL
        self.url = url
        self.available_version = None
        self.stopped = threading.Event()

    def start(self):
        if self.url:
            with suppress(Exception):
                threading.Thread(target=self._run, daemon=True, name="release-monitor").start()

    def stop(self):
        self.stopped.set()

    def _run(self):
        while not self.stopped.is_set():
            self.refresh()
            self.stopped.wait(CHECK_INTERVAL)

    def refresh(self):
        try:
            self.available_version = read_latest(self.url)
        except Exception:
            pass

    def poll(self, skipped=None):
        release = self.available_version
        if not release or self.stopped.is_set():
            return {}
        with suppress(ValueError):
            if skipped and version_parts(skipped) >= version_parts(release):
                return {}
        return {"version": release}
