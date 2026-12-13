import threading
import time
from contextlib import contextmanager


_imports_lock = threading.Lock()
_active_imports = 0
_imports_idle = threading.Event()
_imports_idle.set()
_CHECK_INTERVAL = 0.2
_CPU_SHARE = 0.25
_MIN_CPU_INTERVAL = 0.005


@contextmanager
def pause_compression_during_import():
    global _active_imports
    with _imports_lock:
        _active_imports += 1
        _imports_idle.clear()
    try:
        yield
    finally:
        with _imports_lock:
            _active_imports -= 1
            if not _active_imports:
                _imports_idle.set()


class CompressionPacer:
    def __init__(self, check):
        self._check = check
        self._cpu = time.thread_time()
        self._wall = time.monotonic()

    def __call__(self):
        cpu_used = time.thread_time() - self._cpu
        deadline = self._wall + cpu_used / _CPU_SHARE
        while True:
            self._check()
            if not _imports_idle.wait(_CHECK_INTERVAL):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if cpu_used < _MIN_CPU_INTERVAL:
                return
            time.sleep(min(remaining, _CHECK_INTERVAL))
        self._cpu = time.thread_time()
        self._wall = time.monotonic()
