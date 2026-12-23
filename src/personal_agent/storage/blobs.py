from __future__ import annotations

import hashlib
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


MAX_BLOB_BYTES = 10 * 1024 * 1024  # 10 MiB default attachment ceiling


@dataclass(frozen=True, slots=True)
class StoredBlob:
    artifact_id: str
    object_key: str
    sha256: str
    size_bytes: int


class LocalBlobStore:
    """Content-addressed local BlobStore (compatible with future OSS / R2 migration)."""

    def __init__(self, root: Path, *, max_bytes: int = MAX_BLOB_BYTES) -> None:
        self.root = root.resolve()
        self.max_bytes = max_bytes
        self.root.mkdir(parents=True, exist_ok=True)

    def put_bytes(self, data: bytes, *, namespace: str = "files", suffix: str = "") -> StoredBlob:
        if len(data) > self.max_bytes:
            raise ValueError(
                f"Blob size ({len(data)} bytes) exceeds maximum allowed ({self.max_bytes} bytes)"
            )
        digest = hashlib.sha256(data).hexdigest()
        clean_ns = namespace.strip("/\\") or "files"
        clean_suffix = suffix.lower() if (not suffix or suffix.startswith(".")) else f".{suffix.lower()}"
        id_digest = hashlib.sha256(f"{clean_ns}\0{clean_suffix}\0{digest}".encode("utf-8")).hexdigest()
        artifact_id = f"art_{id_digest[:16]}"
        object_key = f"{clean_ns}/{digest[:2]}/{digest}{clean_suffix}"
        dest = self._resolve_key(object_key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            fd, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=dest.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, dest)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
        return StoredBlob(
            artifact_id=artifact_id,
            object_key=object_key,
            sha256=digest,
            size_bytes=len(data),
        )

    def put_file(self, source: Path, *, namespace: str = "files") -> StoredBlob:
        src = source.resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Blob source file not found: {src}")
        size = src.stat().st_size
        if size > self.max_bytes:
            raise ValueError(
                f"File '{src.name}' ({size} bytes) exceeds maximum allowed ({self.max_bytes} bytes)"
            )
        return self.put_bytes(src.read_bytes(), namespace=namespace, suffix=src.suffix)

    def get_bytes(self, object_key: str, *, expected_sha256: str | None = None) -> bytes:
        dest = self._resolve_key(object_key)
        if not dest.is_file():
            raise FileNotFoundError(f"Blob not found: {object_key}")
        data = dest.read_bytes()
        if expected_sha256 is not None:
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected_sha256:
                raise ValueError(
                    f"Blob integrity check failed for {object_key}: "
                    f"expected {expected_sha256}, got {actual}"
                )
        return data

    def get_text(
        self,
        object_key: str,
        *,
        expected_sha256: str | None = None,
        max_chars: int | None = None,
    ) -> str:
        raw = self.get_bytes(object_key, expected_sha256=expected_sha256)
        text = raw.decode("utf-8", errors="replace")
        if max_chars is not None and len(text) > max_chars:
            return text[:max_chars] + f"\n... [truncated {len(text) - max_chars} chars] ..."
        return text

    def exists(self, object_key: str) -> bool:
        return self._resolve_key(object_key).is_file()

    def delete(self, object_key: str) -> None:
        self._resolve_key(object_key).unlink(missing_ok=True)

    def prune_namespace(
        self,
        namespace: str,
        *,
        max_age_days: float,
        max_total_bytes: int | None = None,
        now: float | None = None,
    ) -> dict[str, int]:
        """Prune expired or over-quota blobs within one namespace (e.g. 'web', 'screenshots', 'undo')."""
        clean_ns = namespace.strip("/\\")
        if not clean_ns or "/" in clean_ns or "\\" in clean_ns or clean_ns in {".", ".."}:
            raise ValueError(f"Invalid blob namespace: {namespace!r}")
        ns_root = (self.root / clean_ns).resolve()
        try:
            ns_root.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Invalid blob namespace: {namespace!r}") from exc
        if not ns_root.is_dir() or ns_root.is_symlink() or ns_root.is_junction():
            return {"removed_files": 0, "freed_bytes": 0}

        cutoff = (time.time() if now is None else float(now)) - max(0.0, float(max_age_days)) * 86400.0
        removed_files = 0
        freed_bytes = 0
        survivors: list[tuple[float, int, Path]] = []

        for root, _dirs, files in os.walk(ns_root, followlinks=False):
            root_p = Path(root)
            for fname in files:
                fpath = root_p / fname
                try:
                    st = fpath.lstat()
                except OSError:
                    continue
                if fpath.is_symlink():
                    continue
                if st.st_mtime <= cutoff:
                    try:
                        fpath.unlink()
                        removed_files += 1
                        freed_bytes += st.st_size
                    except OSError:
                        continue
                else:
                    survivors.append((st.st_mtime, st.st_size, fpath))

        if max_total_bytes is not None and max_total_bytes >= 0 and survivors:
            total_size = sum(item[1] for item in survivors)
            if total_size > max_total_bytes:
                survivors.sort(key=lambda item: item[0])  # oldest first
                for _mtime, sz, fpath in survivors:
                    if total_size <= max_total_bytes:
                        break
                    try:
                        fpath.unlink()
                        removed_files += 1
                        freed_bytes += sz
                        total_size -= sz
                    except OSError:
                        continue

        # Remove now-empty shard subdirectories inside this namespace
        for child in list(ns_root.iterdir()):
            if child.is_dir() and not child.is_symlink() and not child.is_junction():
                try:
                    if not any(child.iterdir()):
                        child.rmdir()
                except OSError:
                    continue

        return {"removed_files": removed_files, "freed_bytes": freed_bytes}

    def _resolve_key(self, object_key: str) -> Path:
        candidate = (self.root / object_key).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Invalid blob object_key: {object_key}") from exc
        return candidate
