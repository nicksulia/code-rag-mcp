"""
Single-instance enforcement for the RAG engine.

Only one engine instance per data directory may own the embedding model
lifecycle. Ownership is an exclusive `flock` on a lock file inside the data
directory, so the kernel releases it automatically if a process dies.
"""

import os
import json
import time
import logging
import threading
from pathlib import Path
from typing import Any, Dict, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None

logger = logging.getLogger("rag.instance")

LOCK_FILENAME = ".rag-instance.lock"

# flock is owned by the open file description, so a second lock attempt from the
# same process would fail. Track in-process owners and share them by data dir.
_process_locks: Dict[str, "InstanceLock"] = {}
_process_locks_guard = threading.RLock()


class InstanceLockError(RuntimeError):
    """Raised when another engine instance already owns the data directory."""


class InstanceLock:
    """Exclusive, per-data-directory ownership claim."""

    def __init__(self, data_dir: str, allow_multi_instance: bool = False):
        self.data_dir = str(Path(data_dir).resolve())
        self.allow_multi_instance = allow_multi_instance
        self.lock_path = Path(self.data_dir) / LOCK_FILENAME
        self._fh = None
        self._refs = 0
        self.acquired = False
        self._lock = threading.RLock()
        self._started_at: Optional[float] = None
        self._http_host: Optional[str] = None
        self._http_port: Optional[int] = None

    def _read_owner(self) -> Dict[str, Any]:
        return read_lock_owner(self.data_dir)

    def _write_owner_metadata(self) -> None:
        """Rewrite lock metadata in-place on the active flock-locked descriptor."""
        if self._fh is None:
            return
        payload: Dict[str, Any] = {
            "pid": os.getpid(),
            "started_at": self._started_at
            if self._started_at is not None
            else time.time(),
            "data_dir": self.data_dir,
        }
        if self._http_host is not None and self._http_port is not None:
            payload["http_host"] = self._http_host
            payload["http_port"] = self._http_port
        self._fh.seek(0)
        self._fh.write(json.dumps(payload, separators=(",", ":")))
        self._fh.truncate()
        self._fh.flush()
        try:
            os.fsync(self._fh.fileno())
        except OSError:
            pass

    def set_http_endpoint(self, host: Optional[str], port: Optional[int]) -> bool:
        """
        Persist or clear the bound HTTP endpoint in `.rag-instance.lock` without
        replacing the file inode so active `flock` ownership stays intact.
        """
        with self._lock:
            if not self.acquired:
                return False
            if host is not None and port is not None:
                self._http_host = str(host)
                self._http_port = int(port)
            else:
                self._http_host = None
                self._http_port = None
            self._write_owner_metadata()
            return True

    def acquire(self) -> bool:
        with self._lock:
            if self.acquired:
                self._refs += 1
                return True

            if fcntl is None:
                logger.warning(
                    "File locking is unavailable on this platform; single-instance enforcement is disabled."
                )
                self._started_at = time.time()
                self.acquired = True
                self._refs = 1
                return True

            Path(self.data_dir).mkdir(parents=True, exist_ok=True)
            # Open read/write without truncating or O_APPEND so existing owner
            # metadata stays intact on lock contention and in-place seek(0)
            # rewrites preserve the flock-locked inode.
            fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o644)
            fh = os.fdopen(fd, "r+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                owner = self._read_owner()
                fh.close()
                message = (
                    f"Another Multi-Repo Code RAG instance (pid {owner.get('pid', 'unknown')}, "
                    f"started {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(owner.get('started_at', time.time())))}) "
                    f"already owns the data directory '{self.data_dir}'. "
                    f"Stop it first, or pass --allow-multi-instance to bypass this check."
                )
                if self.allow_multi_instance:
                    logger.warning(message)
                    self.acquired = False
                    return False
                raise InstanceLockError(message)

            self._fh = fh
            self._started_at = time.time()
            self._http_host = None
            self._http_port = None
            self._write_owner_metadata()
            self.acquired = True
            self._refs = 1
            logger.debug(
                f"Acquired instance lock for '{self.data_dir}' (pid {os.getpid()})"
            )
            return True

    def release(self):
        with self._lock:
            if not self.acquired:
                return
            self._refs -= 1
            if self._refs > 0:
                return
            if self._fh is not None and fcntl is not None:
                if self._http_host is not None or self._http_port is not None:
                    self._http_host = None
                    self._http_port = None
                    try:
                        self._write_owner_metadata()
                    except OSError:
                        pass
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    self._fh.close()
                except Exception:
                    pass
            self._fh = None
            self._http_host = None
            self._http_port = None
            self.acquired = False
        with _process_locks_guard:
            if _process_locks.get(self.data_dir) is self:
                _process_locks.pop(self.data_dir, None)
        logger.debug(f"Released instance lock for '{self.data_dir}'")

    def owner_info(self) -> Dict[str, Any]:
        return self._read_owner()


def read_lock_owner(data_dir: str) -> Dict[str, Any]:
    """Read `.rag-instance.lock` metadata for `data_dir` without acquiring the lock."""
    lock_path = Path(data_dir).resolve() / LOCK_FILENAME
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            data = json.loads(f.read() or "{}")
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def acquire_instance_lock(
    data_dir: str, allow_multi_instance: bool = False
) -> Optional[InstanceLock]:
    """
    Claims ownership of `data_dir` for this process.

    Repeated calls within the same process share one claim (the CLI and the MCP
    server both build a service against the same data directory).
    """
    resolved = str(Path(data_dir).resolve())
    with _process_locks_guard:
        existing = _process_locks.get(resolved)
        if existing is not None and existing.acquired:
            existing.acquire()
            return existing

        lock = InstanceLock(resolved, allow_multi_instance=allow_multi_instance)
        acquired = lock.acquire()
        if acquired:
            _process_locks[resolved] = lock
            return lock
        return None
