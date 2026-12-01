from __future__ import annotations

import hashlib
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..runtime import AgentRuntime

_ARTIFACT_ID_RE = re.compile(r"^art_[0-9a-f]{16}$")

# Bounded in-memory index: (blob_root_str, artifact_id) -> (rel_key, digest, suffix)
_BLOB_ID_INDEX: dict[tuple[str, str], tuple[str, str, str]] = {}
_BLOB_ID_INDEX_LOCK = Lock()
_MAX_BLOB_INDEX_ENTRIES = 4096

# Strictly allowlisted namespaces for direct artifact lookup:
# - `files` is intentionally EXCLUDED so attached files can ONLY be served via workspace-scoped active
#   `file_bindings` (step 1), preventing cross-workspace /revoke bypass.
# - `undo` is excluded so internal rollback snapshots are never exposed.
_SERVABLE_NAMESPACES: tuple[str, ...] = ("screenshots", "web", "avatars")

_SAFE_MIME_BY_SUFFIX: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".pdf": "application/pdf",
}


class ArtifactRevokedError(PermissionError):
    """Raised when the requested artifact belongs to a revoked file binding."""


@dataclass(frozen=True, slots=True)
class ResolvedArtifact:
    artifact_id: str
    data: bytes
    media_type: str
    filename: str
    sha256: str


def _safe_media_type(suffix: str) -> str:
    low = suffix.lower()
    if low in _SAFE_MIME_BY_SUFFIX:
        return _SAFE_MIME_BY_SUFFIX[low]
    # Never serve raw HTML/SVG/JS inline to prevent XSS inside Electron/browser views
    if low in {".html", ".htm", ".xhtml", ".svg", ".js", ".mjs"}:
        return "text/plain; charset=utf-8"
    guessed, _ = mimetypes.guess_type(f"file{low}")
    if guessed and not guessed.startswith(("text/html", "image/svg")):
        return guessed
    return "application/octet-stream"


def resolve_artifact(
    runtime: AgentRuntime,
    artifact_id: str,
    *,
    session_id: str | None = None,
) -> ResolvedArtifact:
    """Safely resolve a registered LocalBlobStore artifact_id (never arbitrary filesystem paths; enforces /revoke)."""
    clean_id = artifact_id.strip()
    if not _ARTIFACT_ID_RE.fullmatch(clean_id):
        raise ValueError(f"Invalid artifact_id format: '{artifact_id}'")

    # 1. Check file_bindings first so revoked attachments are strictly blocked (HTTP 410 Gone)
    all_bindings = runtime.store.list_file_bindings(session_id=session_id, active_only=False)
    matching = [b for b in all_bindings if b.artifact_id == clean_id]
    if matching:
        active = next((b for b in matching if b.status == "active"), None)
        if active is None:
            raise ArtifactRevokedError(f"Artifact '{clean_id}' has been revoked and is no longer accessible.")
        raw = runtime.blobs.get_bytes(active.object_key, expected_sha256=active.sha256)
        suffix = Path(active.filename).suffix or Path(active.object_key).suffix
        return ResolvedArtifact(
            artifact_id=clean_id,
            data=raw,
            media_type=_safe_media_type(suffix),
            filename=Path(active.filename).name or f"{clean_id}{suffix}",
            sha256=active.sha256,
        )

    # 2. Check O(1) in-memory blob index before scanning allowlisted LocalBlobStore namespaces
    blob_root = runtime.blobs.root
    root_key = str(blob_root)
    with _BLOB_ID_INDEX_LOCK:
        cached = _BLOB_ID_INDEX.get((root_key, clean_id))
    if cached is not None:
        rel_key, digest, suffix = cached
        try:
            raw = runtime.blobs.get_bytes(rel_key, expected_sha256=digest)
            return ResolvedArtifact(
                artifact_id=clean_id,
                data=raw,
                media_type=_safe_media_type(suffix),
                filename=f"{clean_id}{suffix}",
                sha256=digest,
            )
        except Exception:
            with _BLOB_ID_INDEX_LOCK:
                _BLOB_ID_INDEX.pop((root_key, clean_id), None)

    # 3. Scan allowlisted LocalBlobStore namespaces (screenshots / web / avatars) and populate index
    discovered: list[tuple[str, str, str, str]] = []
    found_entry: tuple[str, str, str] | None = None
    for ns in _SERVABLE_NAMESPACES:
        ns_dir = blob_root / ns
        if not ns_dir.is_dir():
            continue
        for file_path in ns_dir.rglob("*"):
            if not file_path.is_file() or file_path.name.startswith("."):
                continue
            digest = file_path.stem
            suffix = file_path.suffix.lower()
            expected_id = f"art_{hashlib.sha256(f'{ns}\0{suffix}\0{digest}'.encode('utf-8')).hexdigest()[:16]}"
            rel_key = file_path.relative_to(blob_root).as_posix()
            discovered.append((expected_id, rel_key, digest, suffix))
            if expected_id == clean_id:
                found_entry = (rel_key, digest, suffix)

    if discovered:
        with _BLOB_ID_INDEX_LOCK:
            if len(_BLOB_ID_INDEX) + len(discovered) > _MAX_BLOB_INDEX_ENTRIES:
                _BLOB_ID_INDEX.clear()
            for eid, rkey, dig, suf in discovered:
                _BLOB_ID_INDEX[(root_key, eid)] = (rkey, dig, suf)

    if found_entry is not None:
        rel_key, digest, suffix = found_entry
        raw = runtime.blobs.get_bytes(rel_key, expected_sha256=digest)
        return ResolvedArtifact(
            artifact_id=clean_id,
            data=raw,
            media_type=_safe_media_type(suffix),
            filename=f"{clean_id}{suffix}",
            sha256=digest,
        )

    raise FileNotFoundError(f"Artifact not found: {clean_id}")
