"""Single owner of the Messages chats.

Exactly one process may read the chats and answer: the Donna daemon holds an
exclusive flock on data/donna/donna.lock for as long as it runs (the kernel
drops it when the process dies, so a crash never leaves a stale lock). The
AJAP app asks `daemon_running()` and, while it is, leaves Messages to the
daemon (Controller._messages_loop).
"""
from __future__ import annotations

import fcntl
import os

from . import settings


def lock_path(root: str = None) -> str:
    return os.path.join(root or settings.data_root(), "donna.lock")


class OwnerLock:
    def __init__(self, root: str = None):
        self.path = lock_path(root)
        self._fh = None

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

    @property
    def held(self) -> bool:
        return self._fh is not None


def daemon_running(root: str = None) -> bool:
    """Is some process (not through this call) holding the owner lock?"""
    path = lock_path(root)
    if not os.path.exists(path):
        return False
    try:
        fh = open(path, "r")
    except OSError:
        return False
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        fh.close()


def owner_pid(root: str = None) -> int | None:
    try:
        with open(lock_path(root)) as fh:
            return int(fh.read().strip() or 0) or None
    except (OSError, ValueError):
        return None
