from __future__ import annotations

import os
from pathlib import Path

import pytest

from codex_bridge.config import BridgeConfig, ConfigurationError
from codex_bridge.config_file import active_config_source


@pytest.fixture(autouse=True)
def isolate_user_config_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in tuple(os.environ):
        if name.startswith("CODEX_BRIDGE_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEX_BRIDGE_CONFIG", str(tmp_path / "missing-config.toml"))


def test_config_example_is_valid_and_uses_only_secret_references() -> None:
    from codex_bridge.config_file import load_user_config

    example_path = Path(__file__).resolve().parents[1] / "config.example.toml"

    config = load_user_config(path=example_path)

    assert config["bridge"]["allowed_roots"] == [r"C:\path\to\allowed"]
    assert config["tunnel"]["control_plane"]["api_key"] == "env:TUNNEL_API_KEY"


def test_empty_allowed_roots_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_BRIDGE_ALLOWED_ROOTS", raising=False)

    config = BridgeConfig.from_env()

    assert config.allowed_roots == ()


def test_mcp_events_are_disabled_by_default() -> None:
    config = BridgeConfig.from_sources(environ={}, config_data={})

    events = getattr(config, "mcp_events", None)
    assert events is not None, "BridgeConfig must expose MCP Events settings"
    assert events.enabled is False
    assert events.default_ttl_seconds == 3600
    assert events.max_ttl_seconds == 86400


def test_mcp_events_environment_overrides_toml_settings(tmp_path) -> None:
    config = BridgeConfig.from_sources(
        environ={
            "CODEX_BRIDGE_MCP_EVENTS_ENABLED": "true",
            "CODEX_BRIDGE_MCP_EVENTS_DB_PATH": str(tmp_path / "environment.sqlite3"),
            "CODEX_BRIDGE_MCP_EVENTS_DEFAULT_TTL_SECONDS": "120",
        },
        config_data={
            "mcp_events": {
                "enabled": False,
                "db_path": str(tmp_path / "config.sqlite3"),
                "default_ttl_seconds": 600,
                "max_ttl_seconds": 80000,
                "webhook_timeout_seconds": 15,
                "max_retries": 2,
            }
        },
    )

    assert config.mcp_events.enabled is True
    assert config.mcp_events.db_path == tmp_path / "environment.sqlite3"
    assert config.mcp_events.default_ttl_seconds == 120
    assert config.mcp_events.max_ttl_seconds == 80000
    assert config.mcp_events.webhook_timeout_seconds == 15
    assert config.mcp_events.max_retries == 2


def test_mcp_events_local_auth_token_is_optional_and_hidden_from_repr() -> None:
    token = "A" * 32
    unset = BridgeConfig.from_sources(environ={}, config_data={})
    configured = BridgeConfig.from_sources(
        environ={"CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN": token},
        config_data={},
    )

    assert unset.mcp_events.local_auth_token is None
    assert configured.mcp_events.local_auth_token == token
    assert token not in repr(configured)
    assert token not in repr(configured.mcp_events)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "A" * 31,
        "A" * 32 + " ",
        "\t" + "A" * 32,
        "A" * 16 + "\n" + "A" * 16,
        "é" * 32,
        "\x01" * 32,
    ],
)
def test_mcp_events_local_auth_token_rejects_invalid_values_without_echoing_them(
    token: str,
) -> None:
    with pytest.raises(ConfigurationError) as exc_info:
        BridgeConfig.from_sources(
            environ={"CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN": token},
            config_data={},
        )

    assert "CODEX_BRIDGE_MCP_EVENTS_LOCAL_AUTH_TOKEN" in str(exc_info.value)
    if token:
        assert token not in str(exc_info.value)


def test_mcp_events_local_auth_token_cannot_be_configured_in_toml(tmp_path: Path) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "[mcp_events]\nlocal_auth_token = '" + "A" * 32 + "'\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigFileError, match="must not be stored"):
        load_user_config(path=config_path)


def test_mcp_events_toml_section_parses(tmp_path) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "[mcp_events]\n"
        "enabled = true\n"
        f"db_path = '{tmp_path / 'mcp-events.sqlite3'}'\n"
        "default_ttl_seconds = 300\n"
        "max_ttl_seconds = 3600\n"
        "webhook_timeout_seconds = 8\n"
        "max_retries = 1\n",
        encoding="utf-8",
    )

    config = BridgeConfig.from_sources(environ={}, config_data=load_user_config(path=config_path))

    assert config.mcp_events.enabled is True
    assert config.mcp_events.db_path == tmp_path / "mcp-events.sqlite3"
    assert config.mcp_events.default_ttl_seconds == 300
    assert config.mcp_events.max_ttl_seconds == 3600
    assert config.mcp_events.webhook_timeout_seconds == 8
    assert config.mcp_events.max_retries == 1


def test_mcp_events_rejects_invalid_ttl_and_retry_settings() -> None:
    with pytest.raises(ConfigurationError, match="TTL"):
        BridgeConfig.from_sources(
            environ={},
            config_data={"mcp_events": {"default_ttl_seconds": 900, "max_ttl_seconds": 60}},
        )

    with pytest.raises(ConfigurationError, match="non-negative"):
        BridgeConfig.from_sources(
            environ={"CODEX_BRIDGE_MCP_EVENTS_MAX_RETRIES": "-1"}, config_data={}
        )

    with pytest.raises(ConfigurationError, match="TTL"):
        BridgeConfig.from_sources(
            environ={"CODEX_BRIDGE_MCP_EVENTS_MAX_TTL_SECONDS": "86401"}, config_data={}
        )

    with pytest.raises(ConfigurationError, match="max_retries"):
        BridgeConfig.from_sources(
            environ={"CODEX_BRIDGE_MCP_EVENTS_MAX_RETRIES": "4"}, config_data={}
        )


def test_mcp_events_toml_enabled_must_be_boolean(tmp_path) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text("[mcp_events]\nenabled = 'true'\n", encoding="utf-8")

    with pytest.raises(ConfigFileError, match="must be a boolean"):
        load_user_config(path=config_path)


def test_config_parses_host_origin_and_bounded_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_ALLOWED_ROOTS", r"C:\work;D:\repo")
    monkeypatch.setenv("CODEX_BRIDGE_ALLOWED_HOSTS", "bridge.example.com, bridge.example.com:*")
    monkeypatch.setenv("CODEX_BRIDGE_ALLOWED_ORIGINS", "https://chat.example.com")
    monkeypatch.setenv("CODEX_BRIDGE_WAIT_DEFAULT_SECONDS", "20")
    monkeypatch.setenv("CODEX_BRIDGE_WAIT_MAX_SECONDS", "29")

    config = BridgeConfig.from_env()

    assert config.allowed_roots == (r"C:\work", r"D:\repo")
    assert config.allowed_hosts == ("bridge.example.com", "bridge.example.com:*")
    assert config.allowed_origins == ("https://chat.example.com",)
    assert config.wait_max_seconds == 29.0


def test_wait_defaults_match_operational_long_poll_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_BRIDGE_WAIT_DEFAULT_SECONDS", raising=False)
    monkeypatch.delenv("CODEX_BRIDGE_WAIT_MAX_SECONDS", raising=False)

    config = BridgeConfig.from_env()

    assert config.wait_default_seconds == 50.0
    assert config.wait_max_seconds == 55.0


def test_default_wait_cannot_exceed_maximum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_WAIT_DEFAULT_SECONDS", "31")
    monkeypatch.setenv("CODEX_BRIDGE_WAIT_MAX_SECONDS", "30")

    with pytest.raises(ConfigurationError, match="default wait"):
        BridgeConfig.from_env()


def test_wait_maximum_cannot_exceed_hard_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_WAIT_MAX_SECONDS", "56")

    with pytest.raises(ConfigurationError, match="55 seconds"):
        BridgeConfig.from_env()


def test_ui_port_defaults_to_8001(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_BRIDGE_UI_PORT", raising=False)

    config = BridgeConfig.from_env()

    assert config.ui_port == 8001


def test_control_token_is_unset_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_BRIDGE_CONTROL_TOKEN", raising=False)

    config = BridgeConfig.from_env()

    assert config.control_token is None


def test_control_token_accepts_bounded_url_safe_value(monkeypatch: pytest.MonkeyPatch) -> None:
    token = "A_b-9" * 7
    monkeypatch.setenv("CODEX_BRIDGE_CONTROL_TOKEN", token)

    config = BridgeConfig.from_env()

    assert config.control_token == token


@pytest.mark.parametrize(
    "token",
    ["too-short", "A" * 257, "A" * 31 + "."],
)
def test_control_token_rejects_invalid_values_without_echoing_secret(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_CONTROL_TOKEN", token)

    with pytest.raises(ConfigurationError) as exc_info:
        BridgeConfig.from_env()

    assert token not in str(exc_info.value)


def test_ui_port_is_parsed_and_must_differ_from_mcp_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_PORT", "8100")
    monkeypatch.setenv("CODEX_BRIDGE_UI_PORT", "8101")

    config = BridgeConfig.from_env()

    assert config.ui_port == 8101

    monkeypatch.setenv("CODEX_BRIDGE_UI_PORT", "8100")
    with pytest.raises(ConfigurationError, match="must differ"):
        BridgeConfig.from_env()


@pytest.mark.parametrize("value", ["0", "65536", "not-a-port"])
def test_ui_port_rejects_invalid_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_UI_PORT", value)

    with pytest.raises(ConfigurationError, match="CODEX_BRIDGE_UI_PORT"):
        BridgeConfig.from_env()


def test_user_config_file_supplies_bridge_values(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "[bridge]\n"
        f'allowed_roots = ["{root.as_posix()}"]\n'
        'codex_executable = "configured-codex"\n'
        "[console]\nui_port = 8123\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_BRIDGE_CONFIG", str(config_path))
    monkeypatch.delenv("CODEX_BRIDGE_ALLOWED_ROOTS", raising=False)
    monkeypatch.delenv("CODEX_BRIDGE_CODEX_EXECUTABLE", raising=False)
    monkeypatch.delenv("CODEX_BRIDGE_UI_PORT", raising=False)

    config = BridgeConfig.from_env()

    assert config.allowed_roots == (root.as_posix(),)
    assert config.codex_executable == "configured-codex"
    assert config.ui_port == 8123
    assert config.config_mode == "explicit"
    assert config.allowed_roots_source == "configuration"


def test_allowed_roots_source_tracks_cli_environment_and_unknown_destination(
    tmp_path: Path,
) -> None:
    cli = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),),
        environ={},
        config_data={},
    )
    environment = BridgeConfig.from_sources(
        environ={"CODEX_BRIDGE_ALLOWED_ROOTS": str(tmp_path)},
        config_data={},
    )
    unknown = BridgeConfig.from_sources(environ={}, config_data={})

    assert cli.allowed_roots_source == "cli"
    assert environment.allowed_roots_source == "environment"
    assert unknown.allowed_roots_source == "configuration"
    assert cli.config_path is None
    assert environment.config_path is None
    assert unknown.config_mode == "unknown"


def test_console_pinned_repository_config_path_remains_managed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import codex_bridge.config_file as config_file

    managed_path = tmp_path / "config.toml"
    managed_path.write_text("[bridge]\nallowed_roots = []\n", encoding="utf-8")
    monkeypatch.setattr(config_file, "_repository_config_path", lambda: managed_path)

    source = active_config_source({"CODEX_BRIDGE_CONFIG": str(managed_path)})

    assert source.path == managed_path
    assert source.mode == "managed"


def test_user_config_file_supplies_non_secret_github_mcp_values(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "[github_mcp]\n"
        "enabled = false\n"
        'url = "https://example.test/mcp"\n'
        'prefix = "gh_"\n'
        'include = ["get_*"]\n'
        'exclude = ["*_secret"]\n'
        'toolsets = [" context ", "repos "]\n'
        "max_tools = 25\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_BRIDGE_CONFIG", str(config_path))

    config = BridgeConfig.from_env()

    assert config.github_mcp.enabled is False
    assert config.github_mcp.url == "https://example.test/mcp"
    assert config.github_mcp.prefix == "gh_"
    assert config.github_mcp.include == ("get_*",)
    assert config.github_mcp.exclude == ("*_secret",)
    assert config.github_mcp.toolsets == ("context", "repos")
    assert config.github_mcp.max_tools == 25


def test_config_precedence_is_explicit_then_environment_then_file_then_default(
    tmp_path,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[bridge]\nallowed_roots = ["file-root"]\n'
        'codex_executable = "file-codex"\n'
        "[console]\nui_port = 8101\n",
        encoding="utf-8",
    )
    values = {
        "CODEX_BRIDGE_CONFIG": str(config_path),
        "CODEX_BRIDGE_ALLOWED_ROOTS": "env-root",
        "CODEX_BRIDGE_CODEX_EXECUTABLE": "env-codex",
        "CODEX_BRIDGE_UI_PORT": "8102",
    }

    config = BridgeConfig.from_sources(
        explicit_allowed_roots=("cli-root",),
        explicit_codex_executable="cli-codex",
        explicit_ui_port=8103,
        environ=values,
    )

    assert config.allowed_roots == ("cli-root",)
    assert config.codex_executable == "cli-codex"
    assert config.ui_port == 8103


def test_malformed_or_wrong_type_config_fails_fast(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("[bridge\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_BRIDGE_CONFIG", str(config_path))
    with pytest.raises(ConfigurationError, match="TOML"):
        BridgeConfig.from_env()

    config_path.write_text('[bridge]\nallowed_roots = "one-root"\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="allowed_roots"):
        BridgeConfig.from_env()


def test_config_does_not_accept_secret_settings(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text('[tunnel]\ncontrol_token = "secret"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_BRIDGE_CONFIG", str(config_path))

    with pytest.raises(ConfigurationError, match="secret"):
        BridgeConfig.from_env()


def test_empty_and_invalid_allowed_roots_fail_preflight(tmp_path) -> None:
    from codex_bridge import config as config_module

    validate_allowed_roots = config_module.validate_allowed_roots
    with pytest.raises(ConfigurationError, match="allowed root"):
        validate_allowed_roots(())
    with pytest.raises(ConfigurationError, match="absolute"):
        validate_allowed_roots(("relative",))
    with pytest.raises(ConfigurationError, match="existing"):
        validate_allowed_roots((str(tmp_path / "missing"),))

    root = tmp_path / "root"
    root.mkdir()
    assert validate_allowed_roots((str(root),)) == (str(root.resolve()).casefold(),)


def test_file_put_inbox_is_disabled_by_default() -> None:
    config = BridgeConfig.from_sources(environ={}, config_data={})

    assert config.file_put_dir is None


def test_file_put_inbox_is_canonicalized_inside_allowed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    inbox = root / "専用 inbox"
    inbox.mkdir(parents=True)
    monkeypatch.setenv("CODEX_BRIDGE_ALLOWED_ROOTS", os.fspath(root))
    monkeypatch.setenv("CODEX_BRIDGE_FILE_PUT_DIR", os.fspath(inbox))

    config = BridgeConfig.from_env()

    assert config.file_put_dir == os.fspath(inbox.resolve())


@pytest.mark.parametrize("invalid", ["relative", "missing"])
def test_file_put_inbox_rejects_non_absolute_or_missing_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("CODEX_BRIDGE_ALLOWED_ROOTS", os.fspath(root))
    value = invalid if invalid == "relative" else os.fspath(root / invalid)
    monkeypatch.setenv("CODEX_BRIDGE_FILE_PUT_DIR", value)

    with pytest.raises(ConfigurationError, match="file put inbox"):
        BridgeConfig.from_env()


def test_file_put_inbox_must_be_inside_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    monkeypatch.setenv("CODEX_BRIDGE_ALLOWED_ROOTS", os.fspath(root))
    monkeypatch.setenv("CODEX_BRIDGE_FILE_PUT_DIR", os.fspath(outside))

    with pytest.raises(ConfigurationError, match="file put inbox"):
        BridgeConfig.from_env()


def test_file_put_inbox_can_be_configured_in_toml(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    config = BridgeConfig.from_sources(
        environ={},
        config_data={
            "bridge": {"allowed_roots": [os.fspath(tmp_path)], "file_put_dir": os.fspath(inbox)}
        },
    )

    assert config.file_put_dir == os.fspath(inbox.resolve())


def test_github_mcp_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CODEX_BRIDGE_GITHUB_MCP_ENABLED",
        "CODEX_BRIDGE_GITHUB_MCP_URL",
        "CODEX_BRIDGE_GITHUB_MCP_PREFIX",
        "CODEX_BRIDGE_GITHUB_MCP_INCLUDE",
        "CODEX_BRIDGE_GITHUB_MCP_EXCLUDE",
        "CODEX_BRIDGE_GITHUB_MCP_TOOLSETS",
        "CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS",
        "CODEX_BRIDGE_GITHUB_PAT",
    ):
        monkeypatch.delenv(name, raising=False)

    config = BridgeConfig.from_env()

    assert config.github_mcp.enabled is False
    assert config.github_mcp.url == "https://api.githubcopilot.com/mcp/x/all"
    assert config.github_mcp.prefix == "github_"
    assert config.github_mcp.include == ("*",)
    assert config.github_mcp.exclude == ()
    assert config.github_mcp.toolsets == ()
    assert config.github_mcp.max_tools == 0


def test_github_mcp_enabled_requires_dedicated_pat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_ENABLED", "true")
    monkeypatch.delenv("CODEX_BRIDGE_GITHUB_PAT", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "must-not-be-used")

    with pytest.raises(ConfigurationError, match="CODEX_BRIDGE_GITHUB_PAT"):
        BridgeConfig.from_env()


@pytest.mark.parametrize("value", ["-1", "not-an-integer"])
def test_github_mcp_rejects_invalid_max_tools(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS", value)

    with pytest.raises(ConfigurationError, match="MAX_TOOLS"):
        BridgeConfig.from_env()


def test_github_mcp_reads_all_supported_environment_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_ENABLED", "on")
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_URL", "https://example.test/mcp")
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_PREFIX", "gh_")
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_INCLUDE", "get_*, list_*")
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_EXCLUDE", "*_secret")
    monkeypatch.setenv(
        "CODEX_BRIDGE_GITHUB_MCP_TOOLSETS",
        "context,repos,issues,pull_requests,actions",
    )
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_MAX_TOOLS", "25")
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_PAT", "do-not-echo")

    config = BridgeConfig.from_env()

    assert config.github_mcp.enabled is True
    assert config.github_mcp.url == "https://example.test/mcp"
    assert config.github_mcp.prefix == "gh_"
    assert config.github_mcp.include == ("get_*", "list_*")
    assert config.github_mcp.exclude == ("*_secret",)
    assert config.github_mcp.toolsets == (
        "context",
        "repos",
        "issues",
        "pull_requests",
        "actions",
    )
    assert config.github_mcp.max_tools == 25
    assert "do-not-echo" not in repr(config)


def test_github_mcp_trims_toolsets_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_TOOLSETS", "context, repos , issues")

    config = BridgeConfig.from_env()

    assert config.github_mcp.toolsets == ("context", "repos", "issues")


def test_github_mcp_empty_toolsets_environment_is_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_TOOLSETS", "")

    config = BridgeConfig.from_env()

    assert config.github_mcp.toolsets == ()


def test_github_mcp_environment_toolsets_override_config_file(tmp_path, monkeypatch) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[github_mcp]\ntoolsets = ["context", "repos"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_BRIDGE_CONFIG", str(config_path))
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_TOOLSETS", "issues, pull_requests")

    config = BridgeConfig.from_env()

    assert config.github_mcp.toolsets == ("issues", "pull_requests")


@pytest.mark.parametrize("value", ["context,,repos", "context, ,repos"])
def test_github_mcp_rejects_empty_toolset_names(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_TOOLSETS", value)

    with pytest.raises(ConfigurationError, match="toolset"):
        BridgeConfig.from_env()


@pytest.mark.parametrize("value", ["get_[", "get_]", "get_*,,list_*"])
def test_github_mcp_rejects_malformed_glob_patterns(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_INCLUDE", value)

    with pytest.raises(ConfigurationError, match="pattern"):
        BridgeConfig.from_env()


@pytest.mark.parametrize("url", ["http://[invalid", "https://:443/mcp", "https://host:bad/mcp"])
def test_github_mcp_rejects_malformed_url(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("CODEX_BRIDGE_GITHUB_MCP_URL", url)

    with pytest.raises(ConfigurationError, match=r"HTTP\(S\) URL"):
        BridgeConfig.from_env()


def test_implicit_local_execution_target_is_created_by_default() -> None:
    config = BridgeConfig.from_sources(environ={}, config_data={})

    assert [(target.id, target.name, target.kind, target.url) for target in config.targets] == [
        ("local", "Local PC", "local", None)
    ]


def test_execution_targets_parse_dynamic_toml_tables(tmp_path) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[targets.main-pc]\nname = "Main PC"\nkind = "local"\n\n'
        '[targets.notebook]\nname = "Notebook PC"\nkind = "remote"\n'
        'url = "https://example.test/mcp"\n',
        encoding="utf-8",
    )

    config = BridgeConfig.from_sources(environ={}, config_data=load_user_config(path=config_path))

    assert [(target.id, target.name, target.kind, target.url) for target in config.targets] == [
        ("main-pc", "Main PC", "local", None),
        ("notebook", "Notebook PC", "remote", "https://example.test/mcp"),
    ]


def test_execution_target_id_secret_like_substring_is_not_a_secret_setting(tmp_path) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text('[targets.monkey]\nname="Local"\nkind="local"\n', encoding="utf-8")

    config = BridgeConfig.from_sources(environ={}, config_data=load_user_config(path=config_path))

    assert config.targets[0].id == "monkey"


@pytest.mark.parametrize(
    "target_block",
    [
        '[targets."bad:id"]\nname="Machine"\nkind="local"\n',
        '[targets.local]\nname="  "\nkind="local"\n',
        '[targets.one]\nname="One"\nkind="local"\n[targets.two]\nname="Two"\nkind="local"\n',
        '[targets.local]\nname="Local"\nkind="local"\nurl="https://host.test/mcp"\n',
        '[targets.remote]\nname="Remote"\nkind="remote"\n',
    ],
)
def test_execution_targets_reject_invalid_definitions(tmp_path, target_block: str) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(target_block, encoding="utf-8")

    with pytest.raises(ConfigurationError):
        BridgeConfig.from_sources(environ={}, config_data=load_user_config(path=config_path))


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@example.test/mcp",
        "https://example.test/mcp?token=secret",
        "https://example.test/mcp#fragment",
        "http://example.test/mcp",
        "ftp://127.0.0.1/mcp",
    ],
)
def test_execution_targets_reject_unsafe_urls(tmp_path, url: str) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[targets.local]\nname="Local"\nkind="local"\n'
        f'[targets.remote]\nname="Remote"\nkind="remote"\nurl="{url}"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError):
        BridgeConfig.from_sources(environ={}, config_data=load_user_config(path=config_path))


def test_execution_targets_allow_http_only_for_loopback(tmp_path) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[targets.local]\nname="Local"\nkind="local"\n'
        '[targets.remote]\nname="Remote"\nkind="remote"\nurl="http://127.0.0.1:9000/mcp"\n',
        encoding="utf-8",
    )

    config = BridgeConfig.from_sources(environ={}, config_data=load_user_config(path=config_path))

    assert config.targets[1].url == "http://127.0.0.1:9000/mcp"


def test_execution_targets_reject_unknown_and_secret_keys(tmp_path) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[targets.local]\nname="Local"\nkind="local"\npat="secret"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigFileError, match="secret"):
        load_user_config(path=config_path)


def test_execution_targets_reject_more_than_sixteen_targets(tmp_path) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    targets = ['[targets.local]\nname="Local"\nkind="local"\n']
    targets.extend(
        f'[targets.remote-{index}]\nname="Remote {index}"\nkind="remote"\n'
        f'url="https://remote{index}.example.test/mcp"\n'
        for index in range(16)
    )
    config_path.write_text("\n".join(targets), encoding="utf-8")

    with pytest.raises(ConfigurationError, match="16"):
        BridgeConfig.from_sources(environ={}, config_data=load_user_config(path=config_path))


def test_repository_config_is_discovered_before_legacy_user_config(tmp_path, monkeypatch) -> None:
    from codex_bridge import config_file

    package = tmp_path / "src" / "codex_bridge"
    package.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
    monkeypatch.setattr(config_file, "__file__", str(package / "config_file.py"))
    repo_config = tmp_path / "config.toml"
    repo_config.write_text("[bridge]\nport = 8122\n", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))

    assert config_file.default_config_path(environ={}, platform="win32") == repo_config


def test_config_schema_rejects_secret_key_without_echoing_value(tmp_path) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[bridge]\ncontrol_token = "never-print-this-secret-value"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigFileError, match="secret") as exc_info:
        load_user_config(path=config_path)

    assert "never-print-this-secret-value" not in str(exc_info.value)


def test_config_schema_accepts_bridge_listener_and_wait_settings(tmp_path) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[bridge]\nhost = "127.0.0.1"\nport = 8122\n'
        'allowed_hosts = ["localhost"]\nallowed_origins = ["https://example.test"]\n'
        "wait_default_seconds = 25.0\nwait_max_seconds = 40.0\nshutdown_grace_seconds = 4.0\n",
        encoding="utf-8",
    )

    parsed = load_user_config(path=config_path)
    assert parsed["bridge"]["port"] == 8122
    config = BridgeConfig.from_sources(environ={}, config_data=parsed)
    assert (config.host, config.port, config.ui_port) == ("127.0.0.1", 8122, 8001)
    assert config.allowed_hosts == ("localhost",)
    assert config.allowed_origins == ("https://example.test",)
    assert (config.wait_default_seconds, config.wait_max_seconds) == (25.0, 40.0)
    assert config.shutdown_grace_seconds == 4.0


def test_shutdown_grace_seconds_uses_builtin_default() -> None:
    config = BridgeConfig.from_sources(environ={}, config_data={})

    assert config.shutdown_grace_seconds == 3.0


def test_shutdown_grace_seconds_environment_overrides_config() -> None:
    config = BridgeConfig.from_sources(
        environ={"CODEX_BRIDGE_SHUTDOWN_GRACE_SECONDS": "2.5"},
        config_data={"bridge": {"shutdown_grace_seconds": 4.0}},
    )

    assert config.shutdown_grace_seconds == 2.5


@pytest.mark.parametrize("value", ["0", "-1"])
def test_shutdown_grace_seconds_rejects_nonpositive_environment_value(value: str) -> None:
    with pytest.raises(ConfigurationError, match="must be a positive number"):
        BridgeConfig.from_sources(
            environ={"CODEX_BRIDGE_SHUTDOWN_GRACE_SECONDS": value}, config_data={}
        )


def test_repository_managed_settings_reject_legacy_environment_conflicts(
    tmp_path, monkeypatch
) -> None:
    from codex_bridge import config_file

    package = tmp_path / "src" / "codex_bridge"
    package.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
    monkeypatch.setattr(config_file, "__file__", str(package / "config_file.py"))
    (tmp_path / "config.toml").write_text("[bridge]\nport = 8122\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="conflicts") as exc_info:
        BridgeConfig.from_sources(environ={"CODEX_BRIDGE_PORT": "8123"})

    assert "8123" not in str(exc_info.value)


def test_workflow_mcp_permissions_default_to_empty_and_parse_as_tuple() -> None:
    default = BridgeConfig.from_sources(environ={}, config_data={})
    configured = BridgeConfig.from_sources(
        environ={},
        config_data={"workflow": {"mcp_permissions": ["read", "write", "execute"]}},
    )

    assert default.workflow_mcp_permissions == ()
    assert configured.workflow_mcp_permissions == ("read", "write", "execute")


def test_strict_workflow_runtime_settings_default_off_and_parse_from_toml(tmp_path: Path) -> None:
    default = BridgeConfig.from_sources(environ={}, config_data={})
    assert default.workflow_strict_runtime_enabled is False
    assert default.workflow_strict_codex_jobs_enabled is False
    assert default.workflow_strict_child_workflows_enabled is False

    config_path = tmp_path / "strict-workflow.toml"
    config_path.write_text(
        "[workflow]\nstrict_runtime_enabled = true\nstrict_codex_jobs_enabled = false\n"
        "strict_child_workflows_enabled = true\n",
        encoding="utf-8",
    )
    configured = BridgeConfig.from_sources(environ={"CODEX_BRIDGE_CONFIG": str(config_path)})

    assert configured.workflow_strict_runtime_enabled is True
    assert configured.workflow_strict_codex_jobs_enabled is False
    assert configured.workflow_strict_child_workflows_enabled is True


@pytest.mark.parametrize(
    "workflow, message",
    [
        ({"strict_runtime_enabled": "true"}, "strict_runtime_enabled"),
        ({"strict_codex_jobs_enabled": 1}, "strict_codex_jobs_enabled"),
        ({"strict_child_workflows_enabled": 1}, "strict_child_workflows_enabled"),
        (
            {"strict_codex_jobs_enabled": True},
            "requires workflow.strict_runtime_enabled",
        ),
        (
            {"strict_child_workflows_enabled": True},
            "requires workflow.strict_runtime_enabled",
        ),
    ],
)
def test_strict_workflow_settings_reject_bad_types_and_invalid_dependency(
    workflow: dict[str, object], message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        BridgeConfig.from_sources(environ={}, config_data={"workflow": workflow})


@pytest.mark.parametrize(
    "setting",
    [
        'strict_runtime_enabled = "true"',
        "strict_runtime_enabled = 1",
        'strict_codex_jobs_enabled = "false"',
        'strict_child_workflows_enabled = "true"',
    ],
)
def test_strict_workflow_settings_require_toml_booleans(tmp_path: Path, setting: str) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "strict-workflow-invalid.toml"
    config_path.write_text(f"[workflow]\n{setting}\n", encoding="utf-8")

    with pytest.raises(ConfigFileError, match="boolean"):
        load_user_config(path=config_path)


def test_strict_workflow_settings_validate_direct_bridge_config_construction() -> None:
    from dataclasses import replace

    base = BridgeConfig.from_sources(environ={}, config_data={})
    with pytest.raises(ConfigurationError, match="workflow.strict_runtime_enabled"):
        replace(base, workflow_strict_runtime_enabled=1)
    with pytest.raises(ConfigurationError, match="workflow.strict_codex_jobs_enabled"):
        replace(base, workflow_strict_codex_jobs_enabled=1)
    with pytest.raises(ConfigurationError, match="workflow.strict_child_workflows_enabled"):
        replace(base, workflow_strict_child_workflows_enabled=1)
    with pytest.raises(ConfigurationError, match="requires workflow.strict_runtime_enabled"):
        replace(base, workflow_strict_codex_jobs_enabled=True)
    with pytest.raises(ConfigurationError, match="requires workflow.strict_runtime_enabled"):
        replace(base, workflow_strict_child_workflows_enabled=True)


@pytest.mark.parametrize(
    "permissions",
    [
        ["admin"],
        ["read", "read"],
        [1],
        "read",
        [" read"],
    ],
)
def test_workflow_mcp_permissions_reject_unknown_duplicate_and_invalid_values(
    permissions: object,
) -> None:
    with pytest.raises(ConfigurationError, match="workflow.mcp_permissions"):
        BridgeConfig.from_sources(
            environ={}, config_data={"workflow": {"mcp_permissions": permissions}}
        )


def test_workflow_mcp_permissions_accept_environment_override_and_managed_conflict(
    tmp_path, monkeypatch
) -> None:
    from codex_bridge import config_file

    configured = BridgeConfig.from_sources(
        environ={"CODEX_BRIDGE_WORKFLOW_MCP_PERMISSIONS": "read,execute"},
        config_data={"workflow": {"mcp_permissions": ["write"]}},
    )
    assert configured.workflow_mcp_permissions == ("read", "execute")

    package = tmp_path / "src" / "codex_bridge"
    package.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
    monkeypatch.setattr(config_file, "__file__", str(package / "config_file.py"))
    (tmp_path / "config.toml").write_text(
        '[workflow]\nmcp_permissions = ["read"]\n', encoding="utf-8"
    )

    with pytest.raises(ConfigurationError, match="conflicts"):
        BridgeConfig.from_sources(environ={"CODEX_BRIDGE_WORKFLOW_MCP_PERMISSIONS": "write"})


@pytest.mark.parametrize(
    "setting",
    [
        'mcp_permissions = "read"',
        "mcp_permissions = [1]",
        'mcp_permissions = ["admin"]',
        'mcp_permissions = ["read", "read"]',
        'unknown = ["read"]',
    ],
)
def test_workflow_mcp_permissions_strict_toml_schema_rejects_invalid_values(
    tmp_path, setting: str
) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "workflow-config.toml"
    config_path.write_text(f"[workflow]\n{setting}\n", encoding="utf-8")

    with pytest.raises(ConfigFileError):
        load_user_config(path=config_path)


def test_tunnel_profile_schema_accepts_references_and_rejects_literal_secrets(tmp_path) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[tunnel.control_plane]\nbase_url = "https://control.example.test"\n'
        'tunnel_id = "bridge-main"\napi_key = "env:TUNNEL_API_KEY"\n'
        '[tunnel.log]\nlevel = "info"\nformat = "json"\n',
        encoding="utf-8",
    )
    parsed = load_user_config(path=config_path)
    assert parsed["tunnel"]["control_plane"]["api_key"] == "env:TUNNEL_API_KEY"

    config_path.write_text(
        '[tunnel.control_plane]\napi_key = "literal-secret-value"\n', encoding="utf-8"
    )
    with pytest.raises(ConfigFileError, match="reference") as exc_info:
        load_user_config(path=config_path)
    assert "literal-secret-value" not in str(exc_info.value)


@pytest.mark.parametrize(
    "extra_headers_table",
    [
        'extra_headers = { "X-Debug-Mode" = "1", "X-Monkey-Key" = "enabled", '
        'Authorization = "env:TUNNEL_MCP_AUTH", Cookie = "file:C:/dummy/cookie.txt" }\n',
        "[tunnel.mcp.extra_headers]\n"
        'X-Debug-Mode = "1"\n'
        'X-Monkey-Key = "enabled"\n'
        'Authorization = "env:TUNNEL_MCP_AUTH"\n'
        'Cookie = "file:C:/dummy/cookie.txt"\n',
    ],
)
def test_tunnel_mcp_schema_preserves_startup_timeout_and_headers(
    tmp_path: Path, extra_headers_table: str
) -> None:
    from codex_bridge.config_file import load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[tunnel.mcp]\nstartup_wait_timeout = "60s"\n' + extra_headers_table,
        encoding="utf-8",
    )

    parsed = load_user_config(path=config_path)

    assert parsed["tunnel"]["mcp"]["startup_wait_timeout"] == "60s"
    assert parsed["tunnel"]["mcp"]["extra_headers"] == {
        "X-Debug-Mode": "1",
        "X-Monkey-Key": "enabled",
        "Authorization": "env:TUNNEL_MCP_AUTH",
        "Cookie": "file:C:/dummy/cookie.txt",
    }


@pytest.mark.parametrize(
    "mcp_settings",
    [
        'extra_headers = "not-a-table"\n',
        'extra_headers = ["not-a-table"]\n',
        'extra_headers = { "X-Count" = 3 }\n',
        '[tunnel.mcp.extra_headers.X-Nested]\nvalue = "not-a-header-string"\n',
        'extra_headers = { "" = "blank-name" }\n',
        'extra_headers = { " Bad-Name" = "invalid-name" }\n',
        'extra_headers = { "X:Bad" = "invalid-name" }\n',
        'extra_headers = { "X-é" = "invalid-name" }\n',
        'extra_headers = { "X-Debug" = "bad\\r\\nX-Injected: yes" }\n',
        'extra_headers = { "X-Debug" = "bad\\u0000value" }\n',
        'extra_headers = { "X-Debug" = "bad\\u0085value" }\n',
        'extra_headers = { "X-Debug" = "bad\\u2028value" }\n',
        'extra_headers = { "X-Debug" = "bad\\u2029value" }\n',
        "startup_wait_timeout = 60\n",
        "startup_wait_timeout = true\n",
    ],
)
def test_tunnel_mcp_schema_rejects_invalid_header_tables_and_timeout_types(
    tmp_path: Path, mcp_settings: str
) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text("[tunnel.mcp]\n" + mcp_settings, encoding="utf-8")

    with pytest.raises(ConfigFileError):
        load_user_config(path=config_path)


@pytest.mark.parametrize(
    "header_name",
    [
        "Authorization",
        "Proxy-Authorization",
        "Cookie",
        "Set-Cookie",
        "X-API-Key",
        "X-API-Key-Value",
        "X-Access-Token",
        "X-Client-Secret",
        "X-User-Credential",
        "X-Authentication-Mode",
    ],
)
@pytest.mark.parametrize("reference", [False, True], ids=["plaintext", "bare-reference"])
def test_tunnel_mcp_credential_headers_reject_plaintext_and_bare_references(
    tmp_path: Path, header_name: str, reference: bool
) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    value = "env:" if reference else "dummy-header-secret-value"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f'[tunnel.mcp.extra_headers]\n"{header_name}" = "{value}"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigFileError) as exc_info:
        load_user_config(path=config_path)

    if value not in {"env:", "file:"}:
        assert value not in str(exc_info.value)


def test_tunnel_mcp_rejects_unknown_keys_without_broadening_schema(tmp_path: Path) -> None:
    from codex_bridge.config_file import ConfigFileError, load_user_config

    config_path = tmp_path / "config.toml"
    config_path.write_text('[tunnel.mcp]\nunknown_option = "value"\n', encoding="utf-8")

    with pytest.raises(ConfigFileError, match="unsupported CodexBridge configuration key"):
        load_user_config(path=config_path)
