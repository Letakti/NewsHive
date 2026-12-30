from __future__ import annotations

import os
from dataclasses import dataclass

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@dataclass
class StartupLock:
    """Single-process lock for polling mode (cross-platform)."""

    path: str
    _fd: int | None = None

    def acquire(self) -> bool:
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            if os.name == "nt":
                self._acquire_windows(fd)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False

        self._fd = fd
        self._write_pid(fd)
        return True

    @staticmethod
    def _acquire_windows(fd: int) -> None:
        # msvcrt.locking блокирует диапазон байт от текущей позиции,
        # поэтому файл должен содержать хотя бы один байт.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    @staticmethod
    def _write_pid(fd: int) -> None:
        if os.name == "nt":
            # Байт 0 удерживается блокировкой, PID пишем после него.
            os.lseek(fd, 1, os.SEEK_SET)
            os.ftruncate(fd, 1)
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("utf-8"))

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
