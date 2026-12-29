"""Shared state plumbing for the co-edit scripts: the state directory (owned by
write_guard, the hook, which must load alone) and one locked read-modify-write
helper for small sidecar files (the watcher's ack file, the target-token store)."""

import errno
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from write_guard import WINDOWS, state_dir  # noqa: F401  (state_dir is re-exported)

if WINDOWS:
    import msvcrt
else:
    import fcntl

REPLACE_TRIES = 20


def lock_exclusive(handle) -> None:
    """Wait for the exclusive lock on `handle`; closing the file releases it."""
    if not WINDOWS:
        fcntl.flock(handle, fcntl.LOCK_EX)
        return
    while True:
        os.lseek(handle.fileno(), 0, os.SEEK_SET)  # everyone locks the first byte; the file stays empty
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as e:
            if e.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            time.sleep(0.05)


def replace(source, target: Path, before_retry=lambda: None) -> None:
    """os.replace. Windows refuses while another program has `target` open, which is
    usually over in a moment, so it is retried there for about a second;
    `before_retry` may raise to give up, for instance because `target` changed."""
    for left in reversed(range(REPLACE_TRIES if WINDOWS else 1)):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if not left:
                raise
        time.sleep(0.05)
        before_retry()


class Contents:
    """The file's text while the lock is held (None: missing); set `text` to the
    new contents, or None to delete the file."""

    def __init__(self, text):
        self.text = text


@contextmanager
def locked_text(path: Path, lock: Path, mode: int = 0o600):
    """Exclusive lock on `lock` (created 0600), read `path`, yield Contents; on a
    clean exit replace `path` atomically with `text` (temp file + rename, `mode`),
    or unlink it for None. An exception inside the block writes nothing."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600), "a") as handle:
        lock_exclusive(handle)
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
                if not WINDOWS:  # no permission bits there
                    os.fchmod(stream.fileno(), mode)
                stream.write(contents.text)
                stream.flush()
                os.fsync(stream.fileno())  # a crash must not leave an empty store, which refuses forever
            replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
