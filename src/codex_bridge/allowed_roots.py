from __future__ import annotations

import os
import tempfile
import threading
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import tomlkit

from .config import ConfigurationError, validate_allowed_roots


@dataclass(frozen=True, slots=True)
class AllowedRoot:
    path: str
    source: str


@dataclass(frozen=True, slots=True)
class AllowedRootsSnapshot:
    generation: int
    entries: tuple[AllowedRoot, ...]

    @property
    def roots(self) -> tuple[str, ...]:
        return tuple(entry.path for entry in self.entries)


class AllowedRootsRegistry:
    """Publish immutable, validated allowed-root snapshots to Bridge services."""

    def __init__(self, allowed_roots: Sequence[str], *, source: str) -> None:
        normalized = self._normalize(allowed_roots)
        self._lock = threading.RLock()
        self._snapshot = AllowedRootsSnapshot(
            0, tuple(AllowedRoot(root, source) for root in normalized)
        )

    @property
    def snapshot(self) -> AllowedRootsSnapshot:
        with self._lock:
            return self._snapshot

    @staticmethod
    def _normalize(roots: Sequence[str]) -> tuple[str, ...]:
        if not roots:
            return ()
        validated = validate_allowed_roots(tuple(roots))
        seen: set[str] = set()
        normalized: list[str] = []
        for root in validated:
            identity = os.path.normcase(root)
            if identity not in seen:
                seen.add(identity)
                normalized.append(root)
        return tuple(normalized)

    def add(
        self,
        root: str,
        *,
        source: str,
        before_publish: Callable[[str], None] | None = None,
    ) -> AllowedRootsSnapshot:
        canonical = validate_allowed_roots((root,))[0]
        identity = os.path.normcase(canonical)
        with self._lock:
            current = self._snapshot
            entries = list(current.entries)
            found_index = next(
                (
                    index
                    for index, entry in enumerate(entries)
                    if os.path.normcase(entry.path) == identity
                ),
                None,
            )
            if found_index is not None and source == "temporary":
                return current
            if before_publish is not None:
                before_publish(canonical)
            if found_index is None:
                entries.append(AllowedRoot(canonical, source))
            elif entries[found_index].source == source:
                return current
            else:
                entries[found_index] = AllowedRoot(canonical, source)
            published = AllowedRootsSnapshot(current.generation + 1, tuple(entries))
            self._snapshot = published
            return published


class AllowedRootsOperationError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ManagedAllowedRootsToml:
    """Comment-preserving writer for the selected managed TOML's bridge.allowed_roots."""

    def __init__(self, path: Path, *, expected_digest: str) -> None:
        self._path = path
        self._expected_digest = expected_digest

    def add(self, root: str) -> None:
        try:
            original = self._path.read_bytes()
        except OSError:
            raise AllowedRootsOperationError("persistent_unavailable") from None
        if sha256(original).hexdigest() != self._expected_digest:
            raise AllowedRootsOperationError("config_changed")
        try:
            document = tomlkit.parse(original.decode("utf-8"))
            parsed = tomllib.loads(original.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
            raise AllowedRootsOperationError("config_invalid") from None

        bridge = document.get("bridge")
        parsed_bridge = parsed.get("bridge", {})
        if not isinstance(parsed_bridge, dict):
            raise AllowedRootsOperationError("config_invalid")
        existing = parsed_bridge.get("allowed_roots", [])
        if not isinstance(existing, list) or not all(isinstance(item, str) for item in existing):
            raise AllowedRootsOperationError("config_invalid")
        try:
            existing_canonical = (
                {os.path.normcase(item) for item in validate_allowed_roots(tuple(existing))}
                if existing
                else set()
            )
        except (ConfigurationError, OSError, RuntimeError):
            raise AllowedRootsOperationError("config_invalid") from None
        if os.path.normcase(root) in existing_canonical:
            return

        if bridge is None:
            bridge = tomlkit.table()
            document.add("bridge", bridge)
        if not hasattr(bridge, "get") or not hasattr(bridge, "add"):
            raise AllowedRootsOperationError("config_invalid")
        roots = bridge.get("allowed_roots")
        if roots is None:
            roots = tomlkit.array()
            roots.multiline(False)
            bridge.add("allowed_roots", roots)
        if not isinstance(roots, list):
            raise AllowedRootsOperationError("config_invalid")
        roots.append(root)
        updated = tomlkit.dumps(document).encode("utf-8")
        self._replace_if_unchanged(original, updated)
        self._expected_digest = sha256(updated).hexdigest()

    def _replace_if_unchanged(self, original: bytes, updated: bytes) -> None:
        temporary_path: Path | None = None
        try:
            descriptor, raw_temp_path = tempfile.mkstemp(
                prefix=f".{self._path.name}.", suffix=".tmp", dir=self._path.parent
            )
            temporary_path = Path(raw_temp_path)
            with os.fdopen(descriptor, "wb") as temporary:
                temporary.write(updated)
                temporary.flush()
                os.fsync(temporary.fileno())
            try:
                current = self._path.read_bytes()
            except OSError:
                raise AllowedRootsOperationError("config_changed") from None
            if sha256(current).digest() != sha256(original).digest():
                raise AllowedRootsOperationError("config_changed")
            os.replace(temporary_path, self._path)
            temporary_path = None
        except AllowedRootsOperationError:
            raise
        except OSError:
            raise AllowedRootsOperationError("persist_failed") from None
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink()
                except OSError:
                    pass


class AllowedRootsManager:
    def __init__(
        self,
        registry: AllowedRootsRegistry,
        *,
        persistent_writer: ManagedAllowedRootsToml | None = None,
    ) -> None:
        self.registry = registry
        self._persistent_writer = persistent_writer

    @property
    def persistent_add_available(self) -> bool:
        return self._persistent_writer is not None

    def add(self, root: str, *, persistence: str) -> AllowedRootsSnapshot:
        if persistence == "temporary":
            source = "temporary"
            writer = None
        elif persistence == "permanent":
            if self._persistent_writer is None:
                raise AllowedRootsOperationError("persistent_unavailable")
            source = "managed_toml"
            writer = self._persistent_writer.add
        else:
            raise AllowedRootsOperationError("invalid_request")
        try:
            return self.registry.add(root, source=source, before_publish=writer)
        except ConfigurationError:
            raise AllowedRootsOperationError("invalid_root") from None


def create_allowed_roots_manager(
    registry: AllowedRootsRegistry,
    *,
    config_path: Path | None,
    config_mode: str,
    config_file_digest: str | None,
    roots_source: str,
) -> AllowedRootsManager:
    writer = None
    if (
        roots_source == "managed_toml"
        and config_mode == "managed"
        and config_path is not None
        and config_file_digest is not None
    ):
        writer = ManagedAllowedRootsToml(config_path, expected_digest=config_file_digest)
    return AllowedRootsManager(registry, persistent_writer=writer)
