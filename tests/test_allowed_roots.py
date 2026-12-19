from __future__ import annotations

import hashlib
import os
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from codex_bridge.allowed_roots import (
    AllowedRootsManager,
    AllowedRootsOperationError,
    AllowedRootsRegistry,
    ManagedAllowedRootsToml,
    create_allowed_roots_manager,
)
from codex_bridge.config_file import load_user_config
from codex_bridge.file_tools import FileToolError, FileTools
from codex_bridge.paths import AllowedPathPolicy, PathPolicyError


def test_registry_publishes_immutable_snapshots_to_path_policy_and_file_tools(
    tmp_path: Path,
) -> None:
    initial = tmp_path / "initial"
    added = tmp_path / "added"
    sibling = tmp_path / "initial-sibling"
    for directory in (initial, added, sibling):
        directory.mkdir()
    file_path = added / "note.txt"
    file_path.write_bytes(b"shared registry\n")

    registry = AllowedRootsRegistry((str(initial), str(initial)), source="managed_toml")
    before = registry.snapshot
    policy = AllowedPathPolicy(registry)
    file_tools = FileTools(registry)

    with pytest.raises(PathPolicyError):
        policy.validate_cwd(str(added))
    with pytest.raises(FileToolError):
        file_tools.file_read(str(file_path))
    with pytest.raises(PathPolicyError):
        policy.validate_cwd(str(sibling))

    registry.add(str(added), source="temporary")

    canonical_initial = os.path.normcase(str(initial.resolve()))
    canonical_added = os.path.normcase(str(added.resolve()))
    assert before.roots == (canonical_initial,)
    assert registry.snapshot.generation == 1
    assert registry.snapshot.roots == (canonical_initial, canonical_added)
    assert policy.validate_cwd(str(added)) == str(added.resolve())
    assert file_tools.file_read(str(file_path))["text"] == "shared registry\n"
    assert len(registry.snapshot.entries) == 2


def test_registry_normalizes_symlink_duplicates_and_rejects_invalid_roots(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")

    registry = AllowedRootsRegistry((str(root),), source="configuration")
    snapshot = registry.snapshot
    assert registry.add(str(alias), source="temporary") is snapshot

    with pytest.raises(ValueError):
        registry.add(str(tmp_path / "missing"), source="temporary")
    file_path = tmp_path / "file.txt"
    file_path.write_text("file", encoding="utf-8")
    with pytest.raises(ValueError):
        registry.add(str(file_path), source="temporary")


def test_concurrent_additions_are_serialized_without_lost_roots(tmp_path: Path) -> None:
    roots = [tmp_path / f"root-{index}" for index in range(12)]
    for root in roots:
        root.mkdir()
    registry = AllowedRootsRegistry((), source="none")

    with ThreadPoolExecutor(max_workers=8) as executor:
        snapshots = list(
            executor.map(
                lambda root: registry.add(str(root), source="temporary"),
                roots,
            )
        )

    assert len(snapshots) == len(roots)
    assert registry.snapshot.generation == len(roots)
    assert set(registry.snapshot.roots) == {os.path.normcase(str(root)) for root in roots}


def _managed_config_bytes(root: Path) -> bytes:
    return (
        "# Keep this top-level comment.\n"
        "[bridge]\n"
        f'allowed_roots = ["{root.as_posix()}"] # keep inline comment\n'
        'host = "127.0.0.1"\n'
        "\n"
        "[console]\n"
        "ui_port = 8001 # keep unrelated setting\n"
    ).encode()


def test_managed_toml_add_preserves_comments_and_unrelated_settings(tmp_path: Path) -> None:
    initial = tmp_path / "initial"
    added = tmp_path / "added"
    initial.mkdir()
    added.mkdir()
    path = tmp_path / "config.toml"
    original = _managed_config_bytes(initial)
    path.write_bytes(original)
    writer = ManagedAllowedRootsToml(
        path,
        expected_digest=hashlib.sha256(original).hexdigest(),
    )

    writer.add(os.path.normcase(str(added.resolve())))

    updated_text = path.read_text(encoding="utf-8")
    parsed = tomllib.loads(updated_text)
    assert "# Keep this top-level comment." in updated_text
    assert "# keep inline comment" in updated_text
    assert "# keep unrelated setting" in updated_text
    assert parsed["bridge"]["host"] == "127.0.0.1"
    assert parsed["console"]["ui_port"] == 8001
    assert parsed["bridge"]["allowed_roots"] == [
        str(initial.as_posix()),
        os.path.normcase(str(added.resolve())),
    ]


def test_temporary_addition_is_not_persisted_and_can_be_explicitly_persisted(
    tmp_path: Path,
) -> None:
    initial = tmp_path / "initial"
    temporary = tmp_path / "temporary"
    initial.mkdir()
    temporary.mkdir()
    path = tmp_path / "config.toml"
    original = _managed_config_bytes(initial)
    path.write_bytes(original)
    registry = AllowedRootsRegistry((str(initial),), source="managed_toml")
    manager = AllowedRootsManager(
        registry,
        persistent_writer=ManagedAllowedRootsToml(
            path,
            expected_digest=hashlib.sha256(original).hexdigest(),
        ),
    )

    manager.add(str(temporary), persistence="temporary")
    assert path.read_bytes() == original
    assert registry.snapshot.entries[-1].source == "temporary"

    before_promotion = registry.snapshot
    promoted = manager.add(str(temporary), persistence="permanent")
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert os.path.normcase(str(temporary.resolve())) in {
        os.path.normcase(root) for root in parsed["bridge"]["allowed_roots"]
    }
    assert promoted is registry.snapshot
    assert promoted is not before_promotion
    assert promoted.generation == before_promotion.generation + 1
    assert promoted.entries[-1].source == "managed_toml"
    reloaded = load_user_config(path=path)
    assert os.path.normcase(str(temporary.resolve())) in {
        os.path.normcase(root) for root in reloaded["bridge"]["allowed_roots"]
    }


def test_duplicate_additions_preserve_existing_source_and_generation(tmp_path: Path) -> None:
    persistent = tmp_path / "persistent"
    temporary = tmp_path / "temporary"
    persistent.mkdir()
    temporary.mkdir()
    path = tmp_path / "config.toml"
    original = _managed_config_bytes(persistent)
    path.write_bytes(original)
    registry = AllowedRootsRegistry((str(persistent),), source="managed_toml")
    manager = AllowedRootsManager(
        registry,
        persistent_writer=ManagedAllowedRootsToml(
            path,
            expected_digest=hashlib.sha256(original).hexdigest(),
        ),
    )
    manager.add(str(temporary), persistence="temporary")
    before_duplicates = registry.snapshot

    manager.add(str(persistent), persistence="temporary")
    assert registry.snapshot is before_duplicates
    manager.add(str(temporary), persistence="temporary")
    assert registry.snapshot is before_duplicates
    manager.add(str(persistent), persistence="permanent")

    assert registry.snapshot is before_duplicates
    assert registry.snapshot.generation == before_duplicates.generation
    assert registry.snapshot.entries[0].source == "managed_toml"
    assert registry.snapshot.entries[1].source == "temporary"
    assert path.read_bytes() == original


def test_failed_temporary_root_promotion_preserves_snapshot_and_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    persistent = tmp_path / "persistent"
    temporary = tmp_path / "temporary"
    persistent.mkdir()
    temporary.mkdir()
    path = tmp_path / "config.toml"
    original = _managed_config_bytes(persistent)
    path.write_bytes(original)
    registry = AllowedRootsRegistry((str(persistent),), source="managed_toml")
    manager = AllowedRootsManager(
        registry,
        persistent_writer=ManagedAllowedRootsToml(
            path,
            expected_digest=hashlib.sha256(original).hexdigest(),
        ),
    )
    manager.add(str(temporary), persistence="temporary")
    before_promotion = registry.snapshot

    def fail_replace(_source: str | os.PathLike[str], _target: str | os.PathLike[str]) -> None:
        raise OSError("replace blocked")

    monkeypatch.setattr("codex_bridge.allowed_roots.os.replace", fail_replace)
    with pytest.raises(AllowedRootsOperationError, match="persist_failed"):
        manager.add(str(temporary), persistence="permanent")

    assert registry.snapshot is before_promotion
    assert registry.snapshot.generation == before_promotion.generation
    assert registry.snapshot.entries[-1].source == "temporary"
    assert path.read_bytes() == original
    assert list(tmp_path.glob(".config.toml.*.tmp")) == []


def test_external_toml_change_rejects_persist_without_registry_publish(tmp_path: Path) -> None:
    initial = tmp_path / "initial"
    added = tmp_path / "added"
    initial.mkdir()
    added.mkdir()
    path = tmp_path / "config.toml"
    original = _managed_config_bytes(initial)
    path.write_bytes(original)
    registry = AllowedRootsRegistry((str(initial),), source="managed_toml")
    manager = AllowedRootsManager(
        registry,
        persistent_writer=ManagedAllowedRootsToml(
            path,
            expected_digest=hashlib.sha256(original).hexdigest(),
        ),
    )
    external_update = original + b"\n# updated elsewhere\n"
    path.write_bytes(external_update)
    before = registry.snapshot

    with pytest.raises(AllowedRootsOperationError, match="config_changed"):
        manager.add(str(added), persistence="permanent")

    assert registry.snapshot is before
    assert path.read_bytes() == external_update


def test_failed_atomic_replace_leaves_toml_and_registry_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial = tmp_path / "initial"
    added = tmp_path / "added"
    initial.mkdir()
    added.mkdir()
    path = tmp_path / "config.toml"
    original = _managed_config_bytes(initial)
    path.write_bytes(original)
    registry = AllowedRootsRegistry((str(initial),), source="managed_toml")
    manager = AllowedRootsManager(
        registry,
        persistent_writer=ManagedAllowedRootsToml(
            path,
            expected_digest=hashlib.sha256(original).hexdigest(),
        ),
    )

    def fail_replace(_source: str | os.PathLike[str], _target: str | os.PathLike[str]) -> None:
        raise OSError("replace blocked")

    monkeypatch.setattr("codex_bridge.allowed_roots.os.replace", fail_replace)
    before = registry.snapshot
    with pytest.raises(AllowedRootsOperationError, match="persist_failed"):
        manager.add(str(added), persistence="permanent")

    assert registry.snapshot is before
    assert path.read_bytes() == original
    assert list(tmp_path.glob(".config.toml.*.tmp")) == []


def test_persistent_add_is_rejected_when_managed_destination_is_unavailable(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    manager = AllowedRootsManager(
        AllowedRootsRegistry((), source="cli"),
        persistent_writer=None,
    )

    with pytest.raises(AllowedRootsOperationError, match="persistent_unavailable"):
        manager.add(str(root), persistence="permanent")


def test_persistence_requires_managed_toml_and_configuration_roots(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    path = tmp_path / "config.toml"
    original = _managed_config_bytes(root)
    path.write_bytes(original)
    digest = hashlib.sha256(original).hexdigest()

    cli_manager = create_allowed_roots_manager(
        AllowedRootsRegistry((str(root),), source="cli"),
        config_path=path,
        config_mode="managed",
        config_file_digest=digest,
        roots_source="cli",
    )
    env_manager = create_allowed_roots_manager(
        AllowedRootsRegistry((str(root),), source="environment"),
        config_path=path,
        config_mode="managed",
        config_file_digest=digest,
        roots_source="environment",
    )
    unknown_manager = create_allowed_roots_manager(
        AllowedRootsRegistry((str(root),), source="configuration"),
        config_path=None,
        config_mode="unknown",
        config_file_digest=None,
        roots_source="configuration",
    )
    managed_manager = create_allowed_roots_manager(
        AllowedRootsRegistry((str(root),), source="managed_toml"),
        config_path=path,
        config_mode="managed",
        config_file_digest=digest,
        roots_source="managed_toml",
    )

    assert not cli_manager.persistent_add_available
    assert not env_manager.persistent_add_available
    assert not unknown_manager.persistent_add_available
    assert managed_manager.persistent_add_available
