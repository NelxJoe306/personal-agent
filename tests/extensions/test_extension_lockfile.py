from __future__ import annotations

from pathlib import Path

import pytest

from personal_agent.extensions import ExtensionInstallError, ExtensionLockStore, hash_extension_tree


def test_extension_install_verify_and_tamper_detection(tmp_path: Path) -> None:
    src = tmp_path / "src-ext"
    src.mkdir()
    (src / "plugin.py").write_text("VALUE = 1\n", encoding="utf-8")

    store = ExtensionLockStore(tmp_path / "extensions")
    entry = store.install_local("demo-ext", src, version="1.0.0")
    assert entry.name == "demo-ext"
    assert len(entry.sha256) == 64

    v_ok = store.verify("demo-ext")
    assert v_ok.ok is True

    # Tamper with installed extension file -> verify must catch SHA-256 mismatch
    installed_file = Path(entry.path) / "plugin.py"
    installed_file.write_text("VALUE = 999\n", encoding="utf-8")
    v_bad = store.verify("demo-ext")
    assert v_bad.ok is False
    assert "SHA-256 mismatch" in v_bad.detail


def test_extension_failed_check_preserves_previous_version(tmp_path: Path) -> None:
    v1 = tmp_path / "ext-v1"
    v1.mkdir()
    (v1 / "plugin.py").write_text("VERSION = 1\n", encoding="utf-8")

    v2 = tmp_path / "ext-v2"
    v2.mkdir()
    (v2 / "plugin.py").write_text("VERSION = 2\n", encoding="utf-8")

    store = ExtensionLockStore(tmp_path / "extensions")
    entry_v1 = store.install_local("my-ext", v1, version="1.0.0")

    def _failing_check(_staged: Path) -> None:
        raise RuntimeError("self-check failed")

    with pytest.raises(ExtensionInstallError, match="self-check failed"):
        store.install_local("my-ext", v2, version="2.0.0", check_fn=_failing_check)

    # Previous v1 installation must still be intact and pass hash verification
    assert (Path(entry_v1.path) / "plugin.py").read_text(encoding="utf-8") == "VERSION = 1\n"
    assert store.verify("my-ext").ok is True


def test_extension_lockfile_recovers_from_backup(tmp_path: Path) -> None:
    ext1 = tmp_path / "ext1"
    ext1.mkdir()
    (ext1 / "a.py").write_text("A = 1\n", encoding="utf-8")

    ext2 = tmp_path / "ext2"
    ext2.mkdir()
    (ext2 / "b.py").write_text("B = 2\n", encoding="utf-8")

    store = ExtensionLockStore(tmp_path / "extensions")
    store.install_local("ext1", ext1, version="1.0.0")
    store.install_local("ext2", ext2, version="1.0.0")
    assert store.backup_lock_path.exists()

    # Corrupt lock.json and ensure automatic recovery from lock.json.bak + quarantine copy
    store.lock_path.write_text("not-valid-json", encoding="utf-8")
    recovered = store.load_entries()
    assert "ext1" in recovered
    assert "recovered" in store.last_recovery_notice
    assert len(list(store.extensions_dir.glob("lock.json.corrupt.*"))) == 1


def test_hash_extension_tree_prevents_split_merge_collision(tmp_path: Path) -> None:
    single = tmp_path / "single"
    single.mkdir()
    (single / "a").write_bytes(b"x\x00b\x00y")

    split = tmp_path / "split"
    split.mkdir()
    (split / "a").write_bytes(b"x")
    (split / "b").write_bytes(b"y")

    assert hash_extension_tree(single) != hash_extension_tree(split)


def test_extension_upgrade_recovers_matching_files(tmp_path: Path) -> None:
    source = tmp_path / "plugin.py"
    store = ExtensionLockStore(tmp_path / "extensions")
    source.write_text("VERSION = 1", encoding="utf-8")
    original = store.install_local("demo", source, version="1")
    source.write_text("VERSION = 2", encoding="utf-8")
    upgraded = store.install_local("demo", source, version="2")
    assert upgraded.path != original.path
    store.lock_path.write_text("{", encoding="utf-8")

    assert store.load_entries()["demo"] == original
    assert store.verify("demo").ok
    assert (Path(original.path) / "plugin.py").read_text(encoding="utf-8") == "VERSION = 1"
