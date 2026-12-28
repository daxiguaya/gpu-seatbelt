from __future__ import annotations

import multiprocessing
import time

import pytest

from gpu_seatbelt.locking import InterProcessLock, LockTimeout


def _hold_lock(path: str, ready: multiprocessing.synchronize.Event) -> None:
    with InterProcessLock(path):
        ready.set()
        time.sleep(0.5)


def test_lock_is_exclusive_across_processes(tmp_path) -> None:
    path = str(tmp_path / "gpu.lock")
    ready = multiprocessing.Event()
    process = multiprocessing.Process(target=_hold_lock, args=(path, ready))
    process.start()
    try:
        assert ready.wait(3)
        with pytest.raises(LockTimeout):
            InterProcessLock(path).acquire(timeout=0.1)
    finally:
        process.join(3)
        if process.is_alive():
            process.terminate()
            process.join()
    lock = InterProcessLock(path)
    with lock:
        assert lock.path.exists()


def test_lock_rejects_double_acquire(tmp_path) -> None:
    lock = InterProcessLock(tmp_path / "gpu.lock")
    lock.acquire()
    try:
        with pytest.raises(RuntimeError):
            lock.acquire()
    finally:
        lock.release()
