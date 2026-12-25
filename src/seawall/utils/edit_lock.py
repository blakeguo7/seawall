"""One edit at a time per file, within this process."""

from __future__ import annotations

import asyncio
from pathlib import Path
from weakref import WeakValueDictionary

_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


def edit_lock(path: Path) -> asyncio.Lock:
    """Return the lock for ``path``, which must already be resolved.

    An edit holds it from reading the file until writing it, including the wait for the user's
    approval, so that a second edit in the same turn starts from what the first one wrote. It
    does not stop other writers (a shell command, a sub-agent process, the user's editor): an
    edit must still check that the file is unchanged before writing.
    """
    lock = _locks.get(path)
    if lock is None:
        lock = _locks[path] = asyncio.Lock()
    return lock
