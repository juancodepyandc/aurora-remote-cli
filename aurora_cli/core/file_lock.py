"""Process-wide coordination for filesystem transactions."""
from contextlib import contextmanager
import os
import time


@contextmanager
def exclusive_file_lock(path, *, timeout=30):
    # Keep the lock file: unlinking it could let another process lock a new inode
    # while an existing waiter still holds a descriptor to the old one.
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    if path.is_symlink():
        raise ValueError('Invalid lock path')
    with os.fdopen(os.open(path, flags, 0o600), 'r+b') as lock:
        if os.name == 'nt':
            import msvcrt

            deadline = time.monotonic() + timeout
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Document occupé par un autre terminal')
                    time.sleep(0.05)
        else:
            import fcntl

            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Document occupé par un autre terminal')
                    time.sleep(0.05)
        yield
