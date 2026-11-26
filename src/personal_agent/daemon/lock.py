from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from .models import DaemonAlreadyRunningError


def _lock_fd_nonblocking(fd: int) -> bool:
    """Acquire an exclusive OS-kernel lock on byte 0 without blocking. Automatically released by OS on crash/exit."""
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


def _read_lock_pid(lock_path: Path) -> int | None:
    try:
        # Read starting at byte 1 so Windows mandatory lock on byte 0 never blocks probing the PID.
        with open(lock_path, "rb") as fh:
            fh.seek(1)
            raw = fh.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        data = json.loads(raw)
        pid = data.get("pid")
        return int(pid) if isinstance(pid, int) else None
    except Exception:
        return None


class DaemonInstanceLock:
    """Crash-safe OS-kernel single-instance lock for `personal-agent daemon`."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path.resolve()
        self._file: IO[str] | None = None

    @property
    def acquired(self) -> bool:
        return self._file is not None

    def acquire(self) -> None:
        if self._file is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Open r+/a+ without truncating so we don't clobber a live holder's PID before locking.
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        if not _lock_fd_nonblocking(fd):
            os.close(fd)
            raise DaemonAlreadyRunningError(self.lock_path, holder_pid=_read_lock_pid(self.lock_path))
        file_obj = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            payload = json.dumps(
                {"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat(timespec="seconds")},
                ensure_ascii=False,
            )
            # Byte 0 is the mandatory OS lock byte on Windows; store JSON metadata starting at byte 1.
            file_obj.seek(0)
            file_obj.write(" " + payload)
            file_obj.truncate()
            file_obj.flush()
        except Exception:
            _unlock_fd(file_obj.fileno())
            file_obj.close()
            raise
        self._file = file_obj

    def release(self) -> None:
        if self._file is None:
            return
        try:
            _unlock_fd(self._file.fileno())
        finally:
            try:
                self._file.close()
            finally:
                self._file = None

    def __enter__(self) -> DaemonInstanceLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


def probe_daemon_lock(lock_path: Path) -> tuple[bool, int | None]:
    """Return (is_running, holder_pid) by probing the OS kernel lock without disturbing a live daemon."""
    resolved = lock_path.resolve()
    if not resolved.exists():
        return False, None
    try:
        fd = os.open(str(resolved), os.O_RDWR, 0o600)
    except OSError:
        return True, _read_lock_pid(resolved)
    try:
        if _lock_fd_nonblocking(fd):
            _unlock_fd(fd)
            return False, None
        return True, _read_lock_pid(resolved)
    finally:
        os.close(fd)
