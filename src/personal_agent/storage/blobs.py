from __future__ import annotations

import hashlib
import os
import tempfile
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

    def _resolve_key(self, object_key: str) -> Path:
        candidate = (self.root / object_key).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Invalid blob object_key: {object_key}") from exc
        return candidate
