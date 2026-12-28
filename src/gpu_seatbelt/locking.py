"""Cross-process exclusive lock with OS-managed crash release."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import TracebackType
from typing import Self


class LockTimeout(TimeoutError):
    """Raised when another process holds the GPU ownership lock."""


class InterProcessLock:
    """Advisory process lock; the OS releases it if the owning process exits."""

    def __init__(self, path: str | Path, *, poll_interval: float = 0.1) -> None:
        if poll_interval <= 0:
            raise ValueError("poll_interval must be greater than zero")
        self.path = Path(path)
        self.poll_interval = poll_interval
        self._file = None

    def acquire(self, timeout: float | None = 0.0) -> None:
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative or None")
        if self._file is not None:
            raise RuntimeError("lock instance is already acquired")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                self._try_lock(handle)
                self._file = handle
                return
            except (BlockingIOError, OSError) as exc:
                if isinstance(exc, OSError) and exc.errno not in (None, 11, 13, 36,  errno_access()):
                    handle.close()
                    raise
                if deadline is not None and time.monotonic() >= deadline:
                    handle.close()
                    raise LockTimeout(f"timed out waiting for lock: {self.path}") from exc
                time.sleep(self.poll_interval)

    @staticmethod
    def _try_lock(handle: object) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)  # type: ignore[attr-defined]
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]

    def release(self) -> None:
        handle = self._file
        if handle is None:
            return
        self._file = None
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


def errno_access() -> int:
    """Return EACCES without importing platform-specific constants at module load."""
    import errno

    return errno.EACCES
