from __future__ import annotations

import hmac
import ipaddress
import os
import re
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

from .config_file import (
    WORKFLOW_MCP_PERMISSIONS,
    ConfigFileError,
    _validate_projects,
    active_config_source,
    load_user_config,
    load_user_config_with_digest,
)
from .file_put import validate_file_put_inbox


class ConfigurationError(ValueError):
    """Raised when an environment setting cannot be used safely."""


WAIT_HARD_MAX_SECONDS = 55.0
_TARGET_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)


def validate_allowed_roots(allowed_roots: tuple[str, ...]) -> tuple[str, ...]:
    if not allowed_roots:
        raise ConfigurationError(
            "CODEX_BRIDGE_ALLOWED_ROOTS must contain at least one allowed root"
        )
    canonical: list[str] = []
    for root in allowed_roots:
        if not isinstance(root, str) or not root or not Path(root).is_absolute():
            raise ConfigurationError("allowed roots must be absolute directories")
        try:
            resolved = Path(root).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ConfigurationError("allowed roots must be existing directories") from exc
        if not resolved.is_dir():
            raise ConfigurationError("allowed roots must be existing directories")
        canonical.append(os.path.normcase(os.fspath(resolved)))
    return tuple(canonical)


def _workflow_projects(value: object) -> tuple[WorkflowProjectConfig, ...]:
    try:
        normalized = _validate_projects(value)
    except ConfigFileError as exc:
        raise ConfigurationError(str(exc)) from exc
    return tuple(
        WorkflowProjectConfig(
            id=project_id,
            name=project["name"],
            workspaces=tuple(
                WorkflowWorkspaceConfig(
                    id=workspace_id,
                    name=workspace["name"],
                    path=workspace["path"],
                )
                for workspace_id, workspace in project["workspaces"].items()
            ),
        )
        for project_id, project in normalized.items()
    )


_CONTROL_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,256}", re.ASCII)
_MCP_EVENTS_LOCAL_AUTH_TOKEN_PATTERN = re.compile(r"[\x21-\x7e]{32,}", re.ASCII)


def _control_token(environ: Mapping[str, str]) -> str | None:
    raw = environ.get("CODEX_BRIDGE_CONTROL_TOKEN")
    if raw is None or raw == "":
        return None
    if _CONTROL_TOKEN_PATTERN.fullmatch(raw) is None:
        raise ConfigurationError(
            "CODEX_BRIDGE_CONTROL_TOKEN must be 32-256 ASCII URL-safe characters"
        )
    return raw


def _validate_mcp_events_local_auth_token(raw: object) -> str | None:
    name = "CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN"
    if raw is None:
        return None
    if not isinstance(raw, str) or _MCP_EVENTS_LOCAL_AUTH_TOKEN_PATTERN.fullmatch(raw) is None:
        raise ConfigurationError(
            f"{name} must contain at least 32 printable ASCII characters without whitespace"
        )
    return raw


def _mcp_events_local_auth_token(environ: Mapping[str, str]) -> str | None:
    return _validate_mcp_events_local_auth_token(
        environ.get("CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN")
    )


def _split(value: str | None, separator: str) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(part.strip() for part in value.split(separator) if part.strip())


def _config(
    environ: Mapping[str, str],
    config_data: Mapping[str, Any] | None,
    *,
    path: Path | None = None,
) -> Mapping[str, Any]:
    if config_data is not None:
        return config_data
    try:
        return load_user_config(environ, path=path)
    except ConfigFileError as exc:
        raise ConfigurationError(str(exc)) from exc


_MANAGED_ENV_KEYS: dict[str, tuple[str, str]] = {
    "CODEX_BRIDGE_HOST": ("bridge", "host"),
    "CODEX_BRIDGE_PORT": ("bridge", "port"),
    "CODEX_BRIDGE_ALLOWED_ROOTS": ("bridge", "allowed_roots"),
    "CODEX_BRIDGE_ALLOWED_HOSTS": ("bridge", "allowed_hosts"),
    "CODEX_BRIDGE_ALLOWED_ORIGINS": ("bridge", "allowed_origins"),
    "CODEX_BRIDGE_LAN_ENABLED": ("bridge", "lan_enabled"),
    "CODEX_BRIDGE_CODEX_EXECUTABLE": ("bridge", "codex_executable"),
    "CODEX_BRIDGE_WAIT_DEFAULT_SECONDS": ("bridge", "wait_default_seconds"),
    "CODEX_BRIDGE_WAIT_MAX_SECONDS": ("bridge", "wait_max_seconds"),
    "CODEX_BRIDGE_SHUTDOWN_GRACE_SECONDS": ("bridge", "shutdown_grace_seconds"),
    "CODEX_BRIDGE_FILE_PUT_DIR": ("bridge", "file_put_dir"),
    "CODEX_BRIDGE_UI_PORT": ("console", "ui_port"),
    "CODEX_BRIDGE_ATTACHMENT_STAGING_DIRECTORY": ("console", "attachment_staging_directory"),
    "CODEX_BRIDGE_TUNNEL_EXECUTABLE": ("tunnel", "executable"),
    "CODEX_BRIDGE_TUNNEL_PROFILE": ("tunnel", "profile"),
    "CODEX_BRIDGE_TUNNEL_PROFILE_DIR": ("tunnel", "profile_dir"),
    "CODEX_BRIDGE_GITHUB_MCP_ENABLED": ("github_mcp", "enabled"),
    "CODEX_BRIDGE_GITHUB_MCP_URL": ("github_mcp", "url"),
    "CODEX_BRIDGE_GITHUB_MCP_PREFIX": ("github_mcp", "prefix"),
    "CODEX_BRIDGE_GITHUB_MCP_INCLUDE": ("github_mcp", "include"),
    "CODEX_BRIDGE_GITHUB_MCP_EXCLUDE": ("github_mcp", "exclude"),
    "CODEX_BRIDGE_GITHUB_MCP_TOOLSETS": ("github_mcp", "toolsets"),
    "CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS": ("github_mcp", "max_tools"),
    "CODEX_BRIDGE_WORKFLOW_MCP_PERMISSIONS": ("workflow", "mcp_permissions"),
}
MANAGED_CONFIG_ENVIRONMENT_KEYS = tuple(_MANAGED_ENV_KEYS)


def _reject_managed_environment_conflicts(environ: Mapping[str, str]) -> None:
    for variable, (section, key) in _MANAGED_ENV_KEYS.items():
        if variable in environ:
            raise ConfigurationError(
                f"{variable} conflicts with managed TOML configuration ({section}.{key})"
            )


def _port(value: object, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65_535:
        raise ConfigurationError(f"{source} must be an integer between 1 and 65535")
    return value


def _positive_float(name: str, default: float, environ: Mapping[str, str]) -> float:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a positive number") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} must be a positive number")
    return value


def _event_integer(
    key: str,
    default: int,
    environ: Mapping[str, str],
    section: Mapping[str, Any],
    *,
    allow_zero: bool = False,
) -> int:
    env_name = f"CODEX_BRIDGE_MCP_EVENTS_{key.upper()}"
    raw: object = environ.get(env_name, section.get(key, default))
    if isinstance(raw, str) and env_name in environ:
        try:
            raw = int(raw)
        except ValueError as exc:
            raise ConfigurationError(f"{env_name} must be an integer") from exc
    minimum = 0 if allow_zero else 1
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < minimum:
        qualifier = "non-negative" if allow_zero else "positive"
        raise ConfigurationError(f"{env_name} must be a {qualifier} integer")
    return raw


def _default_events_db_path(environ: Mapping[str, str]) -> Path:
    if sys.platform.startswith("win"):
        root = environ.get("LOCALAPPDATA")
        base = Path(root) if root else Path.home() / "AppData" / "Local"
    else:
        root = environ.get("XDG_STATE_HOME")
        base = Path(root).expanduser() if root else Path.home() / ".local" / "state"
    return base / "CodexBridge" / "mcp_events.sqlite3"


@dataclass(frozen=True, slots=True)
class McpEventsConfig:
    enabled: bool = False
    db_path: Path | None = None
    default_ttl_seconds: int = 3600
    max_ttl_seconds: int = 86400
    webhook_timeout_seconds: int = 10
    max_retries: int = 3
    local_auth_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _validate_mcp_events_local_auth_token(self.local_auth_token)


def _boolean(value: object, source: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ConfigurationError(f"{source} must be a boolean")


def _strict_config_boolean(value: object, source: str) -> bool:
    if type(value) is not bool:
        raise ConfigurationError(f"{source} must be a boolean")
    return value


def _patterns(value: object, source: str, *, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, str):
        parts: Sequence[object] = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = value
    else:
        raise ConfigurationError(f"{source} must be comma-separated patterns or an array")

    normalized: list[str] = []
    for item in parts:
        if not isinstance(item, str) or not item.strip():
            raise ConfigurationError(f"{source} contains an empty pattern")
        pattern = item.strip()
        if "\x00" in pattern:
            raise ConfigurationError(f"{source} contains an invalid pattern")
        bracket_depth = 0
        for character in pattern:
            if character == "[":
                bracket_depth += 1
            elif character == "]":
                if bracket_depth == 0:
                    raise ConfigurationError(f"{source} contains an invalid pattern")
                bracket_depth -= 1
        if bracket_depth:
            raise ConfigurationError(f"{source} contains an invalid pattern")
        normalized.append(pattern)
    return tuple(normalized)


def _toolsets(value: object, source: str) -> tuple[str, ...]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ()
    if isinstance(value, str):
        parts: Sequence[object] = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = value
    else:
        raise ConfigurationError(f"{source} must be comma-separated toolsets or an array")

    normalized: list[str] = []
    for item in parts:
        if not isinstance(item, str) or not item.strip():
            raise ConfigurationError(f"{source} contains an empty toolset")
        normalized.append(item.strip())
    return tuple(normalized)


def _github_url(value: object, source: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{source} must be an HTTP(S) URL")
    url = value.strip()
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        parsed_port = parsed.port
    except ValueError as exc:
        raise ConfigurationError(f"{source} must be an HTTP(S) URL") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (parsed_port is not None and not 1 <= parsed_port <= 65_535)
    ):
        raise ConfigurationError(f"{source} must be an HTTP(S) URL")
    return url


def _github_prefix(value: object, source: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigurationError(f"{source} must not be empty")
    if re.fullmatch(r"[A-Za-z0-9_.-]+", value) is None:
        raise ConfigurationError(f"{source} contains unsupported tool-name characters")
    return value


def _workflow_mcp_permissions(value: object) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)) or any(type(item) is not str for item in value):
        raise ConfigurationError("workflow.mcp_permissions must be an array of strings")
    if len(set(value)) != len(value):
        raise ConfigurationError("workflow.mcp_permissions must not contain duplicates")
    if any(item not in WORKFLOW_MCP_PERMISSIONS for item in value):
        raise ConfigurationError("workflow.mcp_permissions contains an unsupported value")
    return tuple(value)


def _target_url(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigurationError("remote target url must be an HTTP(S) URL")
    if any(character.isspace() or unicodedata.category(character) == "Cc" for character in value):
        raise ConfigurationError("remote target url must be an HTTP(S) URL")
    try:
        parsed = urlparse(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ConfigurationError("remote target url must be an HTTP(S) URL") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or "?" in value
        or "#" in value
        or (port is not None and not 1 <= port <= 65_535)
    ):
        raise ConfigurationError("remote target url must be an HTTP(S) URL")
    loopback = hostname.casefold() == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        pass
    if parsed.scheme == "http" and not loopback:
        raise ConfigurationError("plain HTTP is allowed only for loopback execution targets")
    return value


@dataclass(frozen=True, slots=True)
class ExecutionTargetConfig:
    id: str
    name: str
    kind: Literal["local", "remote"]
    url: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or _TARGET_ID_PATTERN.fullmatch(self.id) is None:
            raise ConfigurationError("execution target id is invalid")
        if not isinstance(self.name, str):
            raise ConfigurationError("execution target name must be a string")
        if any(unicodedata.category(character) == "Cc" for character in self.name):
            raise ConfigurationError("execution target name must not contain control characters")
        normalized_name = self.name.strip()
        if not 1 <= len(normalized_name) <= 100:
            raise ConfigurationError("execution target name must contain 1 to 100 characters")
        object.__setattr__(self, "name", normalized_name)
        if not isinstance(self.kind, str) or self.kind not in {"local", "remote"}:
            raise ConfigurationError("execution target kind must be local or remote")
        if self.kind == "local":
            if self.url is not None:
                raise ConfigurationError("local execution targets must not have a url")
        else:
            object.__setattr__(self, "url", _target_url(self.url))


def _execution_targets(value: object) -> tuple[ExecutionTargetConfig, ...]:
    if value is None:
        return (ExecutionTargetConfig("local", "Local PC", "local"),)
    if not isinstance(value, Mapping) or not value:
        raise ConfigurationError("targets must contain at least one execution target")
    targets: list[ExecutionTargetConfig] = []
    for target_id, definition in value.items():
        if not isinstance(definition, Mapping):
            raise ConfigurationError("execution target definitions must be tables")
        if set(definition) - {"name", "kind", "url"}:
            raise ConfigurationError("execution target contains an unsupported setting")
        name = definition.get("name")
        kind = definition.get("kind")
        if (
            not isinstance(name, str)
            or not isinstance(kind, str)
            or kind not in {"local", "remote"}
        ):
            raise ConfigurationError("execution target name or kind is invalid")
        target = ExecutionTargetConfig(
            id=target_id if isinstance(target_id, str) else "",
            name=name,
            kind=cast(Literal["local", "remote"], kind),
            url=definition.get("url"),
        )
        targets.append(target)
    return _validate_execution_targets(tuple(targets))


def _validate_execution_targets(
    targets: tuple[ExecutionTargetConfig, ...],
) -> tuple[ExecutionTargetConfig, ...]:
    if not isinstance(targets, tuple):
        raise ConfigurationError("targets must be an immutable tuple")
    if not targets:
        raise ConfigurationError("targets must contain at least one execution target")
    if len(targets) > 16:
        raise ConfigurationError("a maximum of 16 execution targets may be configured")
    if not all(isinstance(target, ExecutionTargetConfig) for target in targets):
        raise ConfigurationError("targets must contain execution target configurations")
    if sum(target.kind == "local" for target in targets) != 1:
        raise ConfigurationError("explicit targets must contain exactly one local target")
    if len({target.id for target in targets}) != len(targets):
        raise ConfigurationError("execution target ids must be unique")
    return targets


@dataclass(frozen=True, slots=True)
class GitHubMcpConfig:
    enabled: bool = False
    url: str = "https://api.githubcopilot.com/mcp/x/all"
    prefix: str = "github_"
    include: tuple[str, ...] = ("*",)
    exclude: tuple[str, ...] = ()
    toolsets: tuple[str, ...] = ()
    max_tools: int = 0
    pat: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigurationError("github_mcp.enabled must be a boolean")
        _github_url(self.url, "github_mcp.url")
        _github_prefix(self.prefix, "github_mcp.prefix")
        _patterns(self.include, "github_mcp.include", default=("*",))
        _patterns(self.exclude, "github_mcp.exclude", default=())
        object.__setattr__(self, "toolsets", _toolsets(self.toolsets, "github_mcp.toolsets"))
        if isinstance(self.max_tools, bool) or not isinstance(self.max_tools, int):
            raise ConfigurationError("CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS must be an integer")
        if self.max_tools < 0:
            raise ConfigurationError("CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS must be zero or greater")
        if self.enabled and not self.pat:
            raise ConfigurationError(
                "CODEX_BRIDGE_GITHUB_PAT is required when GitHub MCP is enabled"
            )

    @classmethod
    def from_sources(
        cls,
        *,
        environ: Mapping[str, str],
        config_data: Mapping[str, Any],
    ) -> GitHubMcpConfig:
        def setting(name: str, key: str, default: object) -> object:
            return environ[name] if name in environ else config_data.get(key, default)

        enabled = _boolean(
            setting("CODEX_BRIDGE_GITHUB_MCP_ENABLED", "enabled", False),
            "CODEX_BRIDGE_GITHUB_MCP_ENABLED",
        )
        url = _github_url(
            setting(
                "CODEX_BRIDGE_GITHUB_MCP_URL",
                "url",
                "https://api.githubcopilot.com/mcp/x/all",
            ),
            "CODEX_BRIDGE_GITHUB_MCP_URL",
        )
        prefix = _github_prefix(
            setting("CODEX_BRIDGE_GITHUB_MCP_PREFIX", "prefix", "github_"),
            "CODEX_BRIDGE_GITHUB_MCP_PREFIX",
        )
        include = _patterns(
            setting("CODEX_BRIDGE_GITHUB_MCP_INCLUDE", "include", ("*",)),
            "CODEX_BRIDGE_GITHUB_MCP_INCLUDE",
            default=("*",),
        )
        exclude = _patterns(
            setting("CODEX_BRIDGE_GITHUB_MCP_EXCLUDE", "exclude", ()),
            "CODEX_BRIDGE_GITHUB_MCP_EXCLUDE",
            default=(),
        )
        toolsets = _toolsets(
            setting("CODEX_BRIDGE_GITHUB_MCP_TOOLSETS", "toolsets", ()),
            "CODEX_BRIDGE_GITHUB_MCP_TOOLSETS",
        )
        raw_max_tools = setting("CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS", "max_tools", 0)
        if isinstance(raw_max_tools, str):
            try:
                max_tools = int(raw_max_tools.strip())
            except ValueError as exc:
                raise ConfigurationError(
                    "CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS must be an integer"
                ) from exc
        elif isinstance(raw_max_tools, int) and not isinstance(raw_max_tools, bool):
            max_tools = raw_max_tools
        else:
            raise ConfigurationError("CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS must be an integer")
        pat = environ.get("CODEX_BRIDGE_GITHUB_PAT") or None
        return cls(
            enabled=enabled,
            url=url,
            prefix=prefix,
            include=include,
            exclude=exclude,
            toolsets=toolsets,
            max_tools=max_tools,
            pat=pat,
        )


@dataclass(frozen=True, slots=True)
class WorkflowWorkspaceConfig:
    id: str
    name: str
    path: str


@dataclass(frozen=True, slots=True)
class WorkflowProjectConfig:
    id: str
    name: str
    workspaces: tuple[WorkflowWorkspaceConfig, ...]


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    host: str
    port: int
    ui_port: int
    allowed_roots: tuple[str, ...]
    allowed_hosts: tuple[str, ...]
    allowed_origins: tuple[str, ...]
    codex_executable: str
    wait_default_seconds: float
    wait_max_seconds: float
    shutdown_grace_seconds: float
    control_token: str | None = None
    lan_enabled: bool = False
    mcp_token: str | None = field(default=None, repr=False)
    cpp_mcp_token: str | None = field(default=None, repr=False)
    file_put_dir: str | None = None
    codex_executable_source: str = "default"
    github_mcp: GitHubMcpConfig = field(default_factory=GitHubMcpConfig)
    targets: tuple[ExecutionTargetConfig, ...] = field(
        default_factory=lambda: (ExecutionTargetConfig("local", "Local PC", "local"),)
    )
    workflow_mcp_permissions: tuple[str, ...] = ()
    mcp_events: McpEventsConfig = field(default_factory=McpEventsConfig)
    workflow_strict_runtime_enabled: bool = False
    workflow_strict_codex_jobs_enabled: bool = False
    workflow_strict_agent_enabled: bool = False
    workflow_strict_child_workflows_enabled: bool = False
    allowed_roots_source: str = "configuration"
    config_path: Path | None = field(default=None, repr=False, compare=False)
    config_mode: str = field(default="unknown", repr=False, compare=False)
    config_file_digest: str | None = field(default=None, repr=False, compare=False)
    projects: tuple[WorkflowProjectConfig, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", _validate_execution_targets(self.targets))
        if any(not isinstance(project, WorkflowProjectConfig) for project in self.projects):
            raise ConfigurationError("projects must contain workflow project definitions")
        project_ids = [project.id for project in self.projects]
        if len(project_ids) != len(set(project_ids)):
            raise ConfigurationError("projects must contain unique workflow project IDs")
        for project in self.projects:
            if (
                not project.id.strip()
                or not project.name.strip()
                or not project.workspaces
                or any(
                    not isinstance(workspace, WorkflowWorkspaceConfig)
                    or not workspace.id.strip()
                    or not workspace.name.strip()
                    or not workspace.path.strip()
                    for workspace in project.workspaces
                )
                or len({workspace.id for workspace in project.workspaces})
                != len(project.workspaces)
            ):
                raise ConfigurationError("project or workspace configuration is invalid")
        object.__setattr__(
            self,
            "workflow_mcp_permissions",
            _workflow_mcp_permissions(self.workflow_mcp_permissions),
        )
        if type(self.workflow_strict_runtime_enabled) is not bool:
            raise ConfigurationError("workflow.strict_runtime_enabled must be a boolean")
        if type(self.workflow_strict_codex_jobs_enabled) is not bool:
            raise ConfigurationError("workflow.strict_codex_jobs_enabled must be a boolean")
        if type(self.workflow_strict_agent_enabled) is not bool:
            raise ConfigurationError("workflow.strict_agent_enabled must be a boolean")
        if type(self.workflow_strict_child_workflows_enabled) is not bool:
            raise ConfigurationError("workflow.strict_child_workflows_enabled must be a boolean")
        if self.workflow_strict_codex_jobs_enabled and not self.workflow_strict_runtime_enabled:
            raise ConfigurationError(
                "workflow.strict_codex_jobs_enabled requires workflow.strict_runtime_enabled"
            )
        if self.workflow_strict_agent_enabled and not self.workflow_strict_runtime_enabled:
            raise ConfigurationError(
                "workflow.strict_agent_enabled requires workflow.strict_runtime_enabled"
            )
        if (
            self.workflow_strict_child_workflows_enabled
            and not self.workflow_strict_runtime_enabled
        ):
            raise ConfigurationError(
                "workflow.strict_child_workflows_enabled requires workflow.strict_runtime_enabled"
            )
        if self.mcp_token is not None and _CONTROL_TOKEN_PATTERN.fullmatch(self.mcp_token) is None:
            raise ConfigurationError(
                "CODEX_BRIDGE_MCP_TOKEN must be 32-256 ASCII URL-safe characters"
            )
        if (
            self.cpp_mcp_token is not None
            and _CONTROL_TOKEN_PATTERN.fullmatch(self.cpp_mcp_token) is None
        ):
            raise ConfigurationError(
                "CODEX_BRIDGE_CPP_MCP_TOKEN must be 32-256 ASCII URL-safe characters"
            )
        if (
            self.cpp_mcp_token is not None
            and self.mcp_token is not None
            and hmac.compare_digest(self.cpp_mcp_token, self.mcp_token)
        ):
            raise ConfigurationError(
                "CODEX_BRIDGE_CPP_MCP_TOKEN must differ from CODEX_BRIDGE_MCP_TOKEN"
            )
        if self.lan_enabled and not self.mcp_token:
            raise ConfigurationError("LAN access requires CODEX_BRIDGE_MCP_TOKEN")
        if self.file_put_dir is not None:
            if not isinstance(self.file_put_dir, str) or not self.file_put_dir:
                raise ConfigurationError("file put inbox must be a configured absolute directory")
            try:
                canonical_inbox = validate_file_put_inbox(self.file_put_dir, self.allowed_roots)
            except ValueError as exc:
                raise ConfigurationError(
                    "file put inbox must be an existing directory inside allowed roots"
                ) from exc
            object.__setattr__(self, "file_put_dir", canonical_inbox)

    @classmethod
    def from_env(cls) -> BridgeConfig:
        return cls.from_sources(environ=os.environ)

    @classmethod
    def from_sources(
        cls,
        *,
        explicit_allowed_roots: tuple[str, ...] | None = None,
        explicit_codex_executable: str | None = None,
        explicit_ui_port: int | None = None,
        environ: Mapping[str, str] | None = None,
        config_data: Mapping[str, Any] | None = None,
    ) -> BridgeConfig:
        values = os.environ if environ is None else environ
        source = None
        config_file_digest: str | None = None
        file_config: Mapping[str, Any]
        if config_data is None:
            try:
                source = active_config_source(values)
                file_config, config_file_digest = load_user_config_with_digest(
                    values, path=source.path
                )
            except ConfigFileError as exc:
                raise ConfigurationError(str(exc)) from exc
        else:
            file_config = config_data
        if source is not None and source.mode == "managed":
            _reject_managed_environment_conflicts(values)
        bridge_config = file_config.get("bridge", {})
        console_config = file_config.get("console", {})
        github_mcp_config = file_config.get("github_mcp", {})
        workflow_config = file_config.get("workflow", {})
        configured_file_put_dir = bridge_config.get("file_put_dir")
        mcp_events_config = file_config.get("mcp_events", {})
        target_config = file_config.get("targets")
        if (
            not isinstance(bridge_config, Mapping)
            or not isinstance(console_config, Mapping)
            or not isinstance(github_mcp_config, Mapping)
            or not isinstance(workflow_config, Mapping)
            or not isinstance(mcp_events_config, Mapping)
        ):
            raise ConfigurationError("CodexBridge configuration sections are malformed")

        projects = _workflow_projects(file_config.get("projects", {}))

        workflow_permissions = _workflow_mcp_permissions(
            _split(values["CODEX_BRIDGE_WORKFLOW_MCP_PERMISSIONS"], ",")
            if "CODEX_BRIDGE_WORKFLOW_MCP_PERMISSIONS" in values
            else workflow_config.get("mcp_permissions", ())
        )
        strict_runtime_enabled = _strict_config_boolean(
            workflow_config.get("strict_runtime_enabled", False),
            "workflow.strict_runtime_enabled",
        )
        strict_codex_jobs_enabled = _strict_config_boolean(
            workflow_config.get("strict_codex_jobs_enabled", False),
            "workflow.strict_codex_jobs_enabled",
        )
        strict_agent_enabled = _strict_config_boolean(
            workflow_config.get("strict_agent_enabled", False),
            "workflow.strict_agent_enabled",
        )
        strict_child_workflows_enabled = _strict_config_boolean(
            workflow_config.get("strict_child_workflows_enabled", False),
            "workflow.strict_child_workflows_enabled",
        )
        if strict_codex_jobs_enabled and not strict_runtime_enabled:
            raise ConfigurationError(
                "workflow.strict_codex_jobs_enabled requires workflow.strict_runtime_enabled"
            )
        if strict_agent_enabled and not strict_runtime_enabled:
            raise ConfigurationError(
                "workflow.strict_agent_enabled requires workflow.strict_runtime_enabled"
            )
        if strict_child_workflows_enabled and not strict_runtime_enabled:
            raise ConfigurationError(
                "workflow.strict_child_workflows_enabled requires workflow.strict_runtime_enabled"
            )

        wait_max = _positive_float(
            "CODEX_BRIDGE_WAIT_MAX_SECONDS",
            float(bridge_config.get("wait_max_seconds", WAIT_HARD_MAX_SECONDS)),
            values,
        )
        wait_default = _positive_float(
            "CODEX_BRIDGE_WAIT_DEFAULT_SECONDS",
            float(bridge_config.get("wait_default_seconds", 50.0)),
            values,
        )

        enabled_raw: object = values.get(
            "CODEX_BRIDGE_MCP_EVENTS_ENABLED", mcp_events_config.get("enabled", False)
        )
        enabled = _boolean(enabled_raw, "CODEX_BRIDGE_MCP_EVENTS_ENABLED")
        db_path_raw: object = values.get(
            "CODEX_BRIDGE_MCP_EVENTS_DB_PATH", mcp_events_config.get("db_path")
        )
        if db_path_raw is None:
            db_path = _default_events_db_path(values)
        elif isinstance(db_path_raw, str) and db_path_raw.strip():
            db_path = Path(db_path_raw.strip()).expanduser()
        else:
            raise ConfigurationError("CODEX_BRIDGE_MCP_EVENTS_DB_PATH must be a non-empty path")
        events_default_ttl = _event_integer("default_ttl_seconds", 3600, values, mcp_events_config)
        events_max_ttl = _event_integer("max_ttl_seconds", 86400, values, mcp_events_config)
        events_timeout = _event_integer("webhook_timeout_seconds", 10, values, mcp_events_config)
        events_retries = _event_integer(
            "max_retries", 3, values, mcp_events_config, allow_zero=True
        )
        if not 60 <= events_default_ttl <= events_max_ttl <= 86_400:
            raise ConfigurationError(
                "MCP Events TTL settings must satisfy 60 <= default <= max <= 86400"
            )
        if events_retries > 3:
            raise ConfigurationError("MCP Events max_retries must not exceed 3")

        if wait_max > WAIT_HARD_MAX_SECONDS:
            raise ConfigurationError(
                f"maximum wait must not exceed {WAIT_HARD_MAX_SECONDS:g} seconds"
            )
        if wait_default > wait_max:
            raise ConfigurationError(
                "default wait cannot exceed the configured default wait maximum"
            )

        if "CODEX_BRIDGE_PORT" in values:
            port_raw: object = values["CODEX_BRIDGE_PORT"]
        else:
            port_raw = bridge_config.get("port", 8000)
        if isinstance(port_raw, int) and not isinstance(port_raw, bool):
            port = port_raw
        elif isinstance(port_raw, str):
            try:
                port = int(port_raw)
            except ValueError as exc:
                raise ConfigurationError("CODEX_BRIDGE_PORT must be an integer") from exc
        else:
            raise ConfigurationError("CODEX_BRIDGE_PORT must be an integer")
        if not 1 <= port <= 65535:
            raise ConfigurationError("CODEX_BRIDGE_PORT must be between 1 and 65535")

        if explicit_ui_port is not None:
            ui_port = _port(explicit_ui_port, "--ui-port")
        elif "CODEX_BRIDGE_UI_PORT" in values:
            try:
                ui_port = _port(int(values["CODEX_BRIDGE_UI_PORT"]), "CODEX_BRIDGE_UI_PORT")
            except ValueError as exc:
                raise ConfigurationError("CODEX_BRIDGE_UI_PORT must be an integer") from exc
        elif "ui_port" in console_config:
            ui_port = _port(console_config["ui_port"], "console.ui_port")
        else:
            ui_port = 8001
        if ui_port == port:
            raise ConfigurationError("CODEX_BRIDGE_UI_PORT must differ from MCP port")

        if explicit_codex_executable is not None:
            executable = explicit_codex_executable.strip()
            executable_source = "explicit"
        elif "CODEX_BRIDGE_CODEX_EXECUTABLE" in values:
            executable = values["CODEX_BRIDGE_CODEX_EXECUTABLE"].strip()
            executable_source = "environment"
        elif "codex_executable" in bridge_config:
            configured_executable = bridge_config["codex_executable"]
            if not isinstance(configured_executable, str):
                raise ConfigurationError("bridge.codex_executable must be a string")
            executable = configured_executable.strip()
            executable_source = "config"
        else:
            executable = "codex"
            executable_source = "default"
        if not executable:
            raise ConfigurationError("CODEX_BRIDGE_CODEX_EXECUTABLE must not be empty")

        if explicit_allowed_roots is not None:
            allowed_roots = tuple(explicit_allowed_roots)
            allowed_roots_source = "cli"
        elif "CODEX_BRIDGE_ALLOWED_ROOTS" in values:
            allowed_roots = _split(values["CODEX_BRIDGE_ALLOWED_ROOTS"], os.pathsep)
            allowed_roots_source = "environment"
        else:
            raw_roots = bridge_config.get("allowed_roots", ())
            allowed_roots = tuple(raw_roots) if isinstance(raw_roots, list) else ()
            allowed_roots_source = (
                "managed_toml"
                if source is not None and source.mode == "managed"
                else "configuration"
            )

        if "CODEX_BRIDGE_FILE_PUT_DIR" in values:
            file_put_dir = values["CODEX_BRIDGE_FILE_PUT_DIR"].strip() or None
        elif configured_file_put_dir is None:
            file_put_dir = None
        elif isinstance(configured_file_put_dir, str):
            file_put_dir = configured_file_put_dir.strip() or None
        else:
            raise ConfigurationError("bridge.file_put_dir must be a string")

        return cls(
            host=values.get("CODEX_BRIDGE_HOST", bridge_config.get("host", "127.0.0.1")).strip()
            or "127.0.0.1",
            port=port,
            ui_port=ui_port,
            allowed_roots=allowed_roots,
            allowed_hosts=(
                _split(values["CODEX_BRIDGE_ALLOWED_HOSTS"], ",")
                if "CODEX_BRIDGE_ALLOWED_HOSTS" in values
                else tuple(bridge_config.get("allowed_hosts", ()))
            ),
            allowed_origins=(
                _split(values["CODEX_BRIDGE_ALLOWED_ORIGINS"], ",")
                if "CODEX_BRIDGE_ALLOWED_ORIGINS" in values
                else tuple(bridge_config.get("allowed_origins", ()))
            ),
            codex_executable=executable,
            wait_default_seconds=wait_default,
            wait_max_seconds=wait_max,
            shutdown_grace_seconds=_positive_float(
                "CODEX_BRIDGE_SHUTDOWN_GRACE_SECONDS",
                float(bridge_config.get("shutdown_grace_seconds", 3.0)),
                values,
            ),
            control_token=_control_token(values),
            lan_enabled=_boolean(
                values.get("CODEX_BRIDGE_LAN_ENABLED", bridge_config.get("lan_enabled", False)),
                "bridge.lan_enabled",
            ),
            mcp_token=values.get("CODEX_BRIDGE_MCP_TOKEN") or None,
            cpp_mcp_token=values.get("CODEX_BRIDGE_CPP_MCP_TOKEN") or None,
            file_put_dir=file_put_dir,
            codex_executable_source=executable_source,
            github_mcp=GitHubMcpConfig.from_sources(
                environ=values,
                config_data=github_mcp_config,
            ),
            workflow_mcp_permissions=workflow_permissions,
            workflow_strict_runtime_enabled=strict_runtime_enabled,
            workflow_strict_codex_jobs_enabled=strict_codex_jobs_enabled,
            workflow_strict_agent_enabled=strict_agent_enabled,
            workflow_strict_child_workflows_enabled=strict_child_workflows_enabled,
            allowed_roots_source=allowed_roots_source,
            config_path=None if source is None else source.path,
            config_mode="unknown" if source is None else source.mode,
            config_file_digest=config_file_digest,
            targets=_execution_targets(target_config),
            projects=projects,
            mcp_events=McpEventsConfig(
                enabled=enabled,
                db_path=db_path,
                default_ttl_seconds=events_default_ttl,
                max_ttl_seconds=events_max_ttl,
                webhook_timeout_seconds=events_timeout,
                max_retries=events_retries,
                local_auth_token=_mcp_events_local_auth_token(values),
            ),
        )
