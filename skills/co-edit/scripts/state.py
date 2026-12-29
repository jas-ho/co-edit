"""Shared state plumbing for the co-edit scripts: the state directory (owned by
write_guard, the hook, which must load alone) and one locked read-modify-write
helper for small sidecar files (the watcher's ack file, the target-token store)."""

import fcntl
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from write_guard import state_dir  # noqa: F401  (re-exported)


class Contents:
    """The file's text while the lock is held (None: missing); set `text` to the
    new contents, or None to delete the file."""

    def __init__(self, text):
        self.text = text


@contextmanager
def locked_text(path: Path, lock: Path, mode: int = 0o600):
    """Exclusive flock on `lock` (created 0600), read `path`, yield Contents; on a
    clean exit replace `path` atomically with `text` (temp file + rename, `mode`),
    or unlink it for None. An exception inside the block writes nothing."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = None
        contents = Contents(text)
        yield contents
        if contents.text is None:
            path.unlink(missing_ok=True)
            return
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), mode)
                stream.write(contents.text)
                stream.flush()
                os.fsync(stream.fileno())  # a crash must not leave an empty store, which refuses forever
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
