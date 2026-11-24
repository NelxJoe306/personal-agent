from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LOCK_SCHEMA_VERSION = 1
_IGNORED_PARTS = {"__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


class ExtensionInstallError(RuntimeError):
    """Raised when staging, verification, or atomic publish of a local extension fails."""


@dataclass(frozen=True, slots=True)
class ExtensionLockEntry:
    name: str
    version: str
    path: str
    sha256: str
    installed_at: str


@dataclass(frozen=True, slots=True)
class VerificationResult:
    name: str
    ok: bool
    expected_sha256: str
    actual_sha256: str
    detail: str = ""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def hash_extension_tree(root: Path) -> str:
    """Compute a collision-resistant SHA-256 digest over a file or directory tree.

    Each file is hashed independently and combined using explicit path byte-length
    prefixes so splitting/merging files or embedding NUL bytes cannot collide.
    """
    target = root.resolve()
    if not target.exists():
        raise FileNotFoundError(f"Extension path does not exist: {target}")
    digest = hashlib.sha256()
    if target.is_file():
        name_bytes = target.name.encode("utf-8")
        file_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        digest.update(f"S:{len(name_bytes)}:".encode("utf-8"))
        digest.update(name_bytes)
        digest.update(f":{file_sha}\n".encode("utf-8"))
        return digest.hexdigest()

    files: list[Path] = []
    for path in target.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(target).parts
        if any(part in _IGNORED_PARTS for part in rel_parts) or path.suffix == ".pyc":
            continue
        files.append(path)
    files.sort(key=lambda p: p.relative_to(target).as_posix())

    for path in files:
        rel_bytes = path.relative_to(target).as_posix().encode("utf-8")
        file_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"F:{len(rel_bytes)}:".encode("utf-8"))
        digest.update(rel_bytes)
        digest.update(f":{file_sha}\n".encode("utf-8"))
    return digest.hexdigest()


def _copy_ignore(_directory: str, names: list[str]) -> set[str]:
    return {n for n in names if n in _IGNORED_PARTS or n.endswith(".pyc")}


class ExtensionLockStore:
    """Manages local extension staging, SHA-256 lockfile verification, and last_known_good recovery."""

    def __init__(self, extensions_dir: Path) -> None:
        self.extensions_dir = extensions_dir
        self.lock_path = self.extensions_dir / "lock.json"
        self.backup_lock_path = self.extensions_dir / "lock.json.bak"
        self.last_recovery_notice: str = ""

    def _quarantine_corrupt_lock(self) -> Path | None:
        if not self.lock_path.exists():
            return None
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = self.extensions_dir / f"lock.json.corrupt.{stamp}"
        shutil.copy2(self.lock_path, dest)
        return dest

    def load_entries(self) -> dict[str, ExtensionLockEntry]:
        self.last_recovery_notice = ""
        if not self.lock_path.exists():
            return {}
        try:
            return self._parse_lock_file(self.lock_path)
        except Exception as exc:
            quarantined = self._quarantine_corrupt_lock()
            if self.backup_lock_path.exists():
                try:
                    entries = self._parse_lock_file(self.backup_lock_path)
                    shutil.copy2(self.backup_lock_path, self.lock_path)
                    saved_note = f" (corrupt copy: {quarantined.name})" if quarantined else ""
                    self.last_recovery_notice = (
                        f"extensions/lock.json corrupted ({type(exc).__name__}); "
                        f"recovered from last_known_good backup{saved_note}."
                    )
                    return entries
                except Exception:
                    pass
            raise ExtensionInstallError(f"Failed to read extension lockfile: {exc}") from exc

    def _parse_lock_file(self, path: Path) -> dict[str, ExtensionLockEntry]:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("extensions"), dict):
            raise ValueError("Invalid lockfile structure")
        result: dict[str, ExtensionLockEntry] = {}
        for name, item in raw["extensions"].items():
            if not isinstance(item, dict):
                raise ValueError(f"Invalid lock entry for {name}")
            result[str(name)] = ExtensionLockEntry(
                name=str(item["name"]),
                version=str(item["version"]),
                path=str(item["path"]),
                sha256=str(item["sha256"]),
                installed_at=str(item["installed_at"]),
            )
        return result

    def _save_entries(self, entries: dict[str, ExtensionLockEntry]) -> None:
        self.extensions_dir.mkdir(parents=True, exist_ok=True)
        if self.lock_path.exists():
            try:
                self._parse_lock_file(self.lock_path)
                shutil.copy2(self.lock_path, self.backup_lock_path)
            except Exception:
                pass
        payload: dict[str, Any] = {
            "schema_version": LOCK_SCHEMA_VERSION,
            "extensions": {name: asdict(entry) for name, entry in sorted(entries.items())},
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".lock-", dir=self.extensions_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.lock_path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def install_local(
        self,
        name: str,
        source: Path,
        *,
        version: str = "0.1.0",
        check_fn: Callable[[Path], None] | None = None,
    ) -> ExtensionLockEntry:
        clean_name = name.strip()
        if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in {".", ".."}:
            raise ExtensionInstallError(f"Invalid extension name: {name!r}")
        src = source.resolve()
        if not src.exists():
            raise ExtensionInstallError(f"Extension source does not exist: {src}")

        self.extensions_dir.mkdir(parents=True, exist_ok=True)
        staging_root = Path(tempfile.mkdtemp(prefix=f".stage-{clean_name}-", dir=self.extensions_dir))
        staged_target = staging_root / clean_name
        dest = self.extensions_dir / clean_name
        backup_root: Path | None = None

        try:
            if src.is_dir():
                shutil.copytree(src, staged_target, ignore=_copy_ignore)
            else:
                staged_target.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, staged_target / src.name)

            if check_fn is not None:
                check_fn(staged_target)

            digest = hash_extension_tree(staged_target)
            entries = self.load_entries()

            # Atomic swap with rollback protection if dest already exists
            if dest.exists():
                backup_root = Path(
                    tempfile.mkdtemp(prefix=f".backup-{clean_name}-", dir=self.extensions_dir)
                )
                shutil.move(str(dest), str(backup_root / clean_name))

            try:
                shutil.move(str(staged_target), str(dest))
                entry = ExtensionLockEntry(
                    name=clean_name,
                    version=version,
                    path=str(dest.resolve()),
                    sha256=digest,
                    installed_at=_utc_now(),
                )
                entries[clean_name] = entry
                self._save_entries(entries)
            except Exception as publish_exc:
                if dest.exists():
                    shutil.rmtree(dest, ignore_errors=True)
                if backup_root is not None and (backup_root / clean_name).exists():
                    shutil.move(str(backup_root / clean_name), str(dest))
                raise ExtensionInstallError(
                    f"Publish failed for {clean_name}; rolled back to previous version: {publish_exc}"
                ) from publish_exc

            return entry
        except ExtensionInstallError:
            raise
        except Exception as exc:
            raise ExtensionInstallError(f"Failed to install extension {clean_name}: {exc}") from exc
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)
            if backup_root is not None:
                shutil.rmtree(backup_root, ignore_errors=True)

    def verify(self, name: str) -> VerificationResult:
        entries = self.load_entries()
        entry = entries.get(name)
        if entry is None:
            return VerificationResult(name, False, "", "", "Extension not found in lock.json")
        target = Path(entry.path)
        if not target.exists():
            return VerificationResult(name, False, entry.sha256, "", f"Missing path: {target}")
        actual = hash_extension_tree(target)
        if actual != entry.sha256:
            return VerificationResult(
                name,
                False,
                entry.sha256,
                actual,
                "SHA-256 mismatch (extension files were modified or corrupted)",
            )
        return VerificationResult(name, True, entry.sha256, actual, "ok")

    def verify_all(self) -> list[VerificationResult]:
        entries = self.load_entries()
        return [self.verify(name) for name in sorted(entries.keys())]
