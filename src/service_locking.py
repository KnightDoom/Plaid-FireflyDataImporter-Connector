"""Cross-process lifecycle lock shared by service and legacy worker commands."""
import contextlib
from pathlib import Path

import portalocker


@contextlib.contextmanager
def service_lock(path, exclusive=False):
    lock_path = Path(str(path) + ".service.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = (portalocker.LOCK_EX if exclusive else portalocker.LOCK_SH) | portalocker.LOCK_NB
    with portalocker.Lock(str(lock_path), mode="a+b", flags=flags, timeout=0):
        yield
