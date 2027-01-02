from __future__ import annotations

import asyncio
import base64
import os
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from importlib.resources import files as package_files
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, cast

import anyio
from mcp.server import MCPServer
from mcp.server.apps import Apps, ResourceCsp, client_supports_apps
from mcp.server.lowlevel import Server as LowLevelServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Mount

from .activity import ActivityStore
from .allowed_roots import (
    AllowedRootsManager,
    AllowedRootsRegistry,
    create_allowed_roots_manager,
)
from .app_server import AppServerClient
from .bridge import Bridge, BridgeError
from .codex_resolver import CodexResolutionError, resolve_codex_executable
from .config import BridgeConfig, ConfigurationError, validate_allowed_roots
from .execution_targets import ExecutionTargetRouter
from .external_sessions import CodexSessionScanner, ExternalExecutionMonitor
from .file_put import file_put as put_file
from .file_tools import FileTools
from .final_answers import FinalAnswerStore
from .git_tools import git_diff as run_git_diff
from .git_tools import git_status as run_git_status
from .lan_auth import McpAuthMiddleware
from .lifecycle_state import BridgeLifecycleState
from .logging_utils import configure_logging, log_event
from .mcp_events import McpEventsAdapter
from .mcp_events_auth import LocalMcpEventsAuthenticationBackend
from .mcp_remote import RemoteMcpProvider
from .mcp_router import ToolRouter
from .models import ApprovalDecision, ApprovalsReviewer, SandboxMode
from .native_tasks import NativeTaskRegistry
from .observability import (
    MCPObservabilityMiddleware,
    ObservabilityLogger,
)
from .paths import AllowedPathPolicy, PathPolicyError
from .server_instructions import MCP_SERVER_INSTRUCTIONS
from .shutdown_budget import bridge_runtime_shutdown_budget, workflow_manager_shutdown_budget
from .state import StateStore
from .ui_api import ShutdownCallback, create_ui_app
from .ui_server import LocalUiServer, UvicornShutdownController
from .workflows.debug_control_mcp import register_workflow_debug_control_tools
from .workflows.debug_mcp import register_debug_tools
from .workflows.definition_mcp import register_workflow_definition_tools
from .workflows.definition_repository_selection import (
    select_workflow_definition_repository,
)
from .workflows.definitions import WorkflowDefinitionRepository
from .workflows.manager import WorkflowShutdownReport, WorkflowWorkerManager
from .workflows.mcp import register_workflow_tools
from .workflows.run_mcp import register_workflow_run_start_tool
from .workflows.run_task_mcp import register_workflow_task_tools
from .workflows.service import WorkflowService


class RuntimeLike(Protocol):
    bridge: Bridge

    async def start(self) -> None: ...

    async def shutdown(self) -> None: ...


CleanupOperation = Callable[[], Awaitable[Any]]
LifespanFailureCallback = Callable[[str, str], None]

_MCP_HISTORY_CURSOR_PREFIX = "cbh1."


def _encode_mcp_history_cursor(cursor: str) -> str:
    payload = base64.urlsafe_b64encode(cursor.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{_MCP_HISTORY_CURSOR_PREFIX}{payload}"


def _decode_mcp_history_cursor(cursor: str | None) -> str | None:
    if cursor is None or not cursor.startswith(_MCP_HISTORY_CURSOR_PREFIX):
        return cursor
    payload = cursor[len(_MCP_HISTORY_CURSOR_PREFIX) :]
    if not payload:
        return cursor
    padded_payload = payload + "=" * (-len(payload) % 4)
    try:
        decoded = base64.b64decode(padded_payload, altchars=b"-_", validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return cursor
    if not decoded or _encode_mcp_history_cursor(decoded) != cursor:
        return cursor
    return decoded


def _encode_paginated_thread_history_cursors(result: dict[str, Any]) -> dict[str, Any]:
    thread = result.get("thread")
    if not isinstance(thread, Mapping) or not (
        thread.get("historyMode") == "paginated" or thread.get("history_mode") == "paginated"
    ):
        return result
    cursor = result.get("next_cursor")
    if isinstance(cursor, str) and cursor:
        result["next_cursor"] = _encode_mcp_history_cursor(cursor)
    return result


async def _run_cleanup_stage(
    stage: str,
    operation: CleanupOperation,
    timeout: float,
) -> tuple[Any | None, BaseException | None]:
    """Run one cleanup action shielded from its parent, with a local deadline."""
    started = asyncio.get_running_loop().time()
    result: Any | None = None
    failure: BaseException | None = None
    with anyio.CancelScope(shield=True):
        with anyio.move_on_after(timeout) as deadline:
            try:
                result = await operation()
            except BaseException as error:
                failure = error
        if deadline.cancel_called:
            failure = TimeoutError(f"cleanup stage {stage} exceeded its deadline")
        if failure is not None:
            log_event(
                "bridge.cleanup.failure",
                state=stage,
                error_category=type(failure).__name__,
                duration=asyncio.get_running_loop().time() - started,
                process_id=os.getpid(),
            )
    return result, failure


def _shutdown_budget(
    config: BridgeConfig,
    stage_count: int = 9,
    *,
    manager_budget_seconds: float | None = None,
) -> float:
    return bridge_runtime_shutdown_budget(
        config.shutdown_grace_seconds,
        stage_count=stage_count,
        manager_budget_seconds=manager_budget_seconds,
    )


@dataclass(slots=True)
class BridgeRuntime:
    bridge: Bridge
    app_server: AppServerClient
    activity_store: ActivityStore
    config: BridgeConfig
    ui_server: LocalUiServer
    external_monitor: ExternalExecutionMonitor | None = None
    workflow_manager: WorkflowWorkerManager | None = None
    workflow_service: WorkflowService | None = None
    workflow_definitions: WorkflowDefinitionRepository | None = None
    native_task_registry: NativeTaskRegistry | None = None
    allowed_roots_registry: AllowedRootsRegistry | None = None
    allowed_roots_manager: AllowedRootsManager | None = None
    _startup_rollback: set[str] = field(default_factory=set, init=False, repr=False)

    async def start(self) -> None:
        if self.native_task_registry is not None:
            self.native_task_registry.initialize()
        await self.app_server.start()
        try:
            await self.ui_server.start()
        except BaseException:
            with anyio.CancelScope(shield=True):
                _, app_server_error = await _run_cleanup_stage(
                    "runtime_start.app_server_rollback",
                    lambda: self.app_server.shutdown(self.config.shutdown_grace_seconds),
                    self.config.shutdown_grace_seconds,
                )
                if app_server_error is None:
                    self._startup_rollback.add("app_server")
                _, final_answers_error = await _run_cleanup_stage(
                    "runtime_start.final_answers_rollback",
                    lambda: self.bridge.drain_final_answer_writes(close=True),
                    self.config.shutdown_grace_seconds,
                )
                if final_answers_error is None:
                    self._startup_rollback.add("final_answers")
            raise
        refresh_account_auth = getattr(self.bridge, "refresh_account_auth", None)
        if callable(refresh_account_auth):
            asyncio.create_task(refresh_account_auth())
        if self.external_monitor is not None:
            await self.external_monitor.start()
        log_event("bridge.start")

    async def shutdown(self) -> None:
        shutdown_error: BaseException | None = None
        with anyio.CancelScope(shield=True):
            if self.native_task_registry is not None:
                _, error = await _run_cleanup_stage(
                    "runtime.native_task_registry",
                    self.native_task_registry.close,
                    self.config.shutdown_grace_seconds,
                )
                shutdown_error = shutdown_error or error

            async def close_subscriptions() -> None:
                self.activity_store.close_subscriptions()

            _, error = await _run_cleanup_stage(
                "runtime.activity_subscriptions",
                close_subscriptions,
                self.config.shutdown_grace_seconds,
            )
            shutdown_error = shutdown_error or error

            if self.external_monitor is not None:
                _, error = await _run_cleanup_stage(
                    "runtime.external_monitor",
                    self.external_monitor.close,
                    self.config.shutdown_grace_seconds,
                )
                shutdown_error = shutdown_error or error

            interrupt_candidates: tuple[tuple[str, str], ...] | None = None
            snapshotter = getattr(self.bridge, "interrupt_candidates_snapshot", None)
            snapshot_error: BaseException | None = None
            if callable(snapshotter):
                try:
                    interrupt_candidates = tuple(snapshotter())
                except Exception as snapshot_exception:
                    snapshot_error = snapshot_exception
            log_event(
                "workflow.shutdown.interrupt_candidates",
                state="available" if interrupt_candidates is not None else "unavailable",
                interrupt_candidate_count=(
                    len(interrupt_candidates) if interrupt_candidates is not None else None
                ),
                skip_reason=("no_interrupt_candidates" if interrupt_candidates == () else None),
                error_category=(
                    type(snapshot_error).__name__
                    if snapshot_error is not None
                    else "SnapshotUnavailable"
                    if interrupt_candidates is None
                    else None
                ),
                process_id=os.getpid(),
            )

            ownership = WorkflowShutdownReport(frozenset(), self.workflow_manager is None)
            if self.workflow_manager is not None:
                manager = self.workflow_manager
                shutdown_operation: Callable[[], Awaitable[WorkflowShutdownReport]] = (
                    manager.shutdown
                )
                skip_ownership_scan = interrupt_candidates == ()
                if skip_ownership_scan:

                    async def shutdown_idle_manager() -> WorkflowShutdownReport:
                        return await manager.shutdown(ownership_scan_required=False)

                    shutdown_operation = shutdown_idle_manager
                manager_budget_seconds = getattr(
                    manager,
                    "shutdown_budget_seconds",
                    workflow_manager_shutdown_budget(
                        self.config.shutdown_grace_seconds
                    ).total_seconds,
                )
                report, error = await _run_cleanup_stage(
                    "runtime.workflow_manager",
                    shutdown_operation,
                    manager_budget_seconds,
                )
                shutdown_error = shutdown_error or error
                if isinstance(report, WorkflowShutdownReport) and error is None:
                    ownership = report
                else:
                    ownership = WorkflowShutdownReport(
                        frozenset(),
                        False,
                        ("workflow worker shutdown failed",),
                        cleanup_complete=False,
                    )

            if self.workflow_manager is not None:
                scan_status = (
                    "skipped"
                    if ownership.ownership_scan_skipped
                    else "complete"
                    if ownership.ownership_complete
                    else "incomplete"
                )
                log_event(
                    "workflow.shutdown.ownership_scan",
                    scan_status=scan_status,
                    ownership_scan_skipped=ownership.ownership_scan_skipped,
                    cleanup_complete=ownership.cleanup_complete,
                    interrupt_candidate_count=(
                        len(interrupt_candidates) if interrupt_candidates is not None else None
                    ),
                    skip_reason=(
                        "no_interrupt_candidates" if ownership.ownership_scan_skipped else None
                    ),
                    process_id=os.getpid(),
                )

            if ownership.ownership_scan_skipped:
                if not ownership.cleanup_complete:
                    shutdown_error = shutdown_error or RuntimeError(
                        "workflow manager cleanup is incomplete"
                    )
                elif not (interrupt_candidates == () and shutdown_error is None):
                    shutdown_error = shutdown_error or RuntimeError(
                        "workflow shutdown ownership scan was skipped"
                    )
            elif ownership.ownership_complete:
                if interrupt_candidates == ():
                    pass
                else:

                    async def interrupt_active_turns() -> None:
                        if self.workflow_manager is not None:
                            await self.bridge.interrupt_active_turns(
                                wait_seconds=min(0.5, self.config.shutdown_grace_seconds),
                                exclude_turns=ownership.owned_turns,
                            )
                        else:
                            await self.bridge.interrupt_active_turns(
                                wait_seconds=min(0.5, self.config.shutdown_grace_seconds)
                            )

                    _, error = await _run_cleanup_stage(
                        "runtime.interrupt_active_turns",
                        interrupt_active_turns,
                        self.config.shutdown_grace_seconds,
                    )
                    shutdown_error = shutdown_error or error
            else:
                log_event(
                    "workflow.shutdown.ownership_unknown",
                    state="incomplete",
                    owned_turn_count=len(ownership.owned_turns),
                    error_category="WorkflowShutdownIncomplete",
                    process_id=os.getpid(),
                )
                shutdown_error = shutdown_error or RuntimeError(
                    "workflow shutdown ownership is incomplete"
                )

            _, error = await _run_cleanup_stage(
                "runtime.ui_server",
                lambda: self.ui_server.shutdown(self.config.shutdown_grace_seconds),
                self.config.shutdown_grace_seconds,
            )
            shutdown_error = shutdown_error or error

            disconnect_account_auth = getattr(self.bridge, "disconnect_account_auth", None)
            if callable(disconnect_account_auth):

                async def disconnect_auth() -> None:
                    disconnect_account_auth()

                _, error = await _run_cleanup_stage(
                    "runtime.account_auth",
                    disconnect_auth,
                    self.config.shutdown_grace_seconds,
                )
                shutdown_error = shutdown_error or error

            if "app_server" not in self._startup_rollback:
                _, error = await _run_cleanup_stage(
                    "runtime.app_server",
                    lambda: self.app_server.shutdown(self.config.shutdown_grace_seconds),
                    self.config.shutdown_grace_seconds,
                )
                shutdown_error = shutdown_error or error

            if "final_answers" not in self._startup_rollback:
                _, error = await _run_cleanup_stage(
                    "runtime.final_answers",
                    lambda: self.bridge.drain_final_answer_writes(close=True),
                    self.config.shutdown_grace_seconds,
                )
                shutdown_error = shutdown_error or error

            log_event(
                "bridge.shutdown",
                state="failed" if shutdown_error is not None else "complete",
                process_id=os.getpid(),
            )
        if shutdown_error is not None:
            raise shutdown_error


def prepare_config(config: BridgeConfig) -> BridgeConfig:
    allowed_roots = validate_allowed_roots(config.allowed_roots)
    explicit_executable = (
        config.codex_executable if config.codex_executable_source == "explicit" else None
    )
    configured_executable = (
        config.codex_executable if config.codex_executable_source == "config" else None
    )
    try:
        resolution = resolve_codex_executable(
            explicit_executable=explicit_executable,
            config_executable=configured_executable,
        )
    except CodexResolutionError as exc:
        raise ConfigurationError(str(exc)) from exc
    return replace(
        config,
        allowed_roots=allowed_roots,
        codex_executable=resolution.path,
        codex_executable_source=resolution.source,
    )


def build_runtime(
    config: BridgeConfig,
    *,
    shutdown_callback: ShutdownCallback | None = None,
    lifecycle_state: BridgeLifecycleState | None = None,
    final_answer_database_path: Path | None = None,
    allowed_roots_registry: AllowedRootsRegistry | None = None,
    allowed_roots_manager: AllowedRootsManager | None = None,
    observability: ObservabilityLogger | None = None,
) -> BridgeRuntime:
    config = prepare_config(config)
    roots_registry = allowed_roots_registry or AllowedRootsRegistry(
        config.allowed_roots, source=config.allowed_roots_source
    )
    roots_manager = allowed_roots_manager or create_allowed_roots_manager(
        roots_registry,
        config_path=config.config_path,
        config_mode=config.config_mode,
        config_file_digest=config.config_file_digest,
        roots_source=config.allowed_roots_source,
    )
    state = StateStore()
    activity_store = ActivityStore()
    app_server = AppServerClient(config.codex_executable)
    bridge = Bridge(
        app_server,
        state,
        AllowedPathPolicy(roots_registry),
        activity_store=activity_store,
        final_answer_store=FinalAnswerStore(final_answer_database_path),
        wait_default_seconds=config.wait_default_seconds,
        wait_max_seconds=config.wait_max_seconds,
    )
    bridge.observations.external = ExternalExecutionMonitor(
        CodexSessionScanner(allowed_roots=roots_registry)
    )
    app_server.set_handlers(
        on_notification=bridge.handle_notification_async,
        on_server_request=bridge.handle_server_request,
        on_failure=bridge.handle_app_server_failure,
    )
    workflow_manager = WorkflowWorkerManager(
        allowed_roots=roots_registry,
        control_token=config.control_token,
        shutdown_grace_seconds=config.shutdown_grace_seconds,
        enable_isolated_strict_runtime=config.workflow_strict_runtime_enabled,
        enable_isolated_strict_codex_jobs=config.workflow_strict_codex_jobs_enabled,
        enable_strict_agent=config.workflow_strict_agent_enabled,
        enable_strict_child_workflows=config.workflow_strict_child_workflows_enabled,
    )
    workflow_definitions = select_workflow_definition_repository(workflow_manager.state_root)
    workflow_service = WorkflowService(
        workflow_manager,
        codex_bridge_port=config.ui_port,
        enable_isolated_strict_runtime=config.workflow_strict_runtime_enabled,
        enable_isolated_strict_codex_jobs=config.workflow_strict_codex_jobs_enabled,
        enable_strict_agent=config.workflow_strict_agent_enabled,
        enable_strict_child_workflows=config.workflow_strict_child_workflows_enabled,
    )
    native_task_registry = NativeTaskRegistry(workflow_manager.state_root / "native-tasks.sqlite")
    ui_server = LocalUiServer(
        create_ui_app(
            bridge,
            activity_store,
            config,
            shutdown_callback=shutdown_callback,
            lifecycle_state=lifecycle_state,
            workflow_service=workflow_service,
            workflow_definitions=workflow_definitions,
            allowed_roots_manager=roots_manager,
            observability=observability,
        ),
        config.ui_port,
        graceful_shutdown_timeout=config.shutdown_grace_seconds,
    )
    return BridgeRuntime(
        bridge=bridge,
        app_server=app_server,
        activity_store=activity_store,
        config=config,
        ui_server=ui_server,
        external_monitor=bridge.observations.external,
        workflow_manager=workflow_manager,
        workflow_service=workflow_service,
        workflow_definitions=workflow_definitions,
        native_task_registry=native_task_registry,
        allowed_roots_registry=roots_registry,
        allowed_roots_manager=roots_manager,
    )


def _transport_security(config: BridgeConfig) -> TransportSecuritySettings | None:
    if not config.allowed_hosts and not config.allowed_origins:
        if config.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ConfigurationError("non-loopback bind requires at least one allowed host")
        return None
    if config.host not in {"127.0.0.1", "localhost", "::1"} and not config.lan_enabled:
        raise ConfigurationError("non-loopback bind requires explicit LAN enablement")
    allowed_hosts = list(config.allowed_hosts)
    if not allowed_hosts and config.host in {"127.0.0.1", "localhost", "::1"}:
        allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    return TransportSecuritySettings(
        allowed_hosts=allowed_hosts,
        allowed_origins=list(config.allowed_origins),
    )


def _probe_output(value: str | bytes | None, *, limit: int = 4096) -> tuple[str, bool]:
    if value is None:
        return "", False
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
    return text[:limit], len(text) > limit


async def _run_fixed_command_probe() -> dict[str, Any]:
    command = ["git", "--version"]
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            command,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout, stdout_truncated = _probe_output(exc.stdout)
        stderr, stderr_truncated = _probe_output(exc.stderr)
        return {
            "command": command,
            "returncode": None,
            "stdout": stdout,
            "stderr": stderr,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "timed_out": True,
            "elapsed_seconds": round(loop.time() - started_at, 3),
            "codex_invoked": False,
        }
    except OSError:
        return {
            "command": command,
            "returncode": None,
            "stdout": "",
            "stderr": "Unable to start the fixed Git version probe.",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "timed_out": False,
            "elapsed_seconds": round(loop.time() - started_at, 3),
            "codex_invoked": False,
        }

    stdout, stdout_truncated = _probe_output(result.stdout)
    stderr, stderr_truncated = _probe_output(result.stderr)
    return {
        "command": command,
        "returncode": result.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
        "timed_out": False,
        "elapsed_seconds": round(loop.time() - started_at, 3),
        "codex_invoked": False,
    }


async def _run_tool(operation: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    try:
        return await operation()
    except PathPolicyError as exc:
        message = "cwd is outside CODEX_BRIDGE_ALLOWED_ROOTS" if "outside" in str(exc) else str(exc)
        raise ToolError(message) from None
    except BridgeError as exc:
        raise ToolError(str(exc)) from None
    except ValueError as exc:
        raise ToolError(str(exc)) from None


async def _run_sync_tool(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return await asyncio.to_thread(operation)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


def create_app(
    config: BridgeConfig,
    *,
    runtime_factory: Callable[[BridgeConfig], RuntimeLike] | None = None,
    shutdown_callback: ShutdownCallback | None = None,
    lifespan_failure_callback: LifespanFailureCallback | None = None,
    observability: ObservabilityLogger | None = None,
) -> Starlette:
    apps = Apps()
    app_resource_uri = "ui://codexbridge/setup/app.html"
    setup_html = (
        package_files("codex_bridge")
        .joinpath("assets", "codexbridge_setup_app.html")
        .read_text(encoding="utf-8")
    )
    apps.add_html_resource(
        app_resource_uri,
        setup_html,
        name="codexbridge-setup-app",
        title="CodexBridge Setup",
        description="Choose an execution target, model, reasoning effort, and access mode.",
        csp=ResourceCsp(
            connect_domains=[], resource_domains=[], frame_domains=[], base_uri_domains=[]
        ),
    )
    observer = observability or ObservabilityLogger()
    runtime_holder: dict[str, RuntimeLike | None] = {"runtime": None}
    allowed_roots_registry = AllowedRootsRegistry(
        config.allowed_roots, source=config.allowed_roots_source
    )
    allowed_roots_manager = create_allowed_roots_manager(
        allowed_roots_registry,
        config_path=config.config_path,
        config_mode=config.config_mode,
        config_file_digest=config.config_file_digest,
        roots_source=config.allowed_roots_source,
    )
    lifecycle_state = BridgeLifecycleState()

    def bridge() -> Bridge:
        runtime = runtime_holder["runtime"]
        if runtime is None:
            raise RuntimeError("CodexBridge runtime is not started")
        return runtime.bridge

    execution_router = ExecutionTargetRouter(
        config.targets,
        bridge,
        runtime_lookup=lambda: runtime_holder["runtime"],
    )

    def report_lifespan_failure(app: Starlette, phase: str, error: BaseException) -> None:
        if app.state.lifespan_failure is not None:
            return
        category = type(error).__name__
        app.state.lifespan_failure = (phase, category)
        lifecycle_state.update("failed")
        log_event(
            "bridge.lifespan.failure",
            state=phase,
            error_category=category,
            process_id=os.getpid(),
        )
        if lifespan_failure_callback is not None:
            try:
                lifespan_failure_callback(phase, category)
            except BaseException as callback_error:
                log_event(
                    "bridge.lifespan.failure_notify_error",
                    state=phase,
                    error_category=type(callback_error).__name__,
                    process_id=os.getpid(),
                )

    @apps.tool(
        resource_uri=app_resource_uri,
        title="CodexBridge Setup",
        description="Open the CodexBridge target, model, reasoning, and access setup form.",
    )
    async def codex_setup(ctx: Context) -> dict[str, Any]:
        """Return fresh targets and the setup UI's initial selection data."""
        target_result = await execution_router.target_list()
        targets = target_result["targets"]
        result: dict[str, Any] = {
            "targets": targets,
            "selection_required": target_result["selection_required"],
        }
        if len(targets) == 1:
            result["capabilities"] = await execution_router.setup_capabilities(targets[0]["id"])
        target_lines = [
            f"- {target['name']} (id: {target['id']}; "
            f"{'Connected' if target['available'] else 'Unavailable'})"
            for target in targets
        ]
        message = "Available execution targets:\n" + "\n".join(target_lines)
        if result["selection_required"]:
            message += "\nChoose an execution target before starting Codex."
        if client_supports_apps(ctx):
            message += (
                "\nUse the CodexBridge Setup UI to select a target, model, reasoning effort, "
                "access mode, and approval reviewer. Auto-review is the default; Manual uses "
                "the user reviewer."
            )
        else:
            message += "\nA client with MCP Apps support can show the setup selection UI."
        result["message"] = message
        return result

    @apps.tool(
        resource_uri=app_resource_uri,
        visibility=["app"],
        title="Load target model capabilities",
        description="Load current model and reasoning choices for the selected execution target.",
    )
    async def codex_setup_capabilities(target_id: str) -> dict[str, Any]:
        """Load safe model and reasoning choices for one selected target."""
        return await execution_router.setup_capabilities(target_id)

    @apps.tool(
        resource_uri=app_resource_uri,
        visibility=["app"],
        title="Confirm CodexBridge setup",
        description=(
            "Revalidate and confirm the selected target, model, reasoning effort, access mode, "
            "and approvals reviewer."
        ),
    )
    async def codex_setup_confirm(
        target_id: str,
        model: str,
        reasoning_effort: str,
        sandbox_mode: SandboxMode = "inherit",
        approvals_reviewer: ApprovalsReviewer = "auto_review",
    ) -> dict[str, Any]:
        """Revalidate a setup selection against current target capabilities."""
        return await _run_tool(
            lambda: execution_router.confirm_setup(
                target_id,
                model,
                reasoning_effort,
                sandbox_mode=sandbox_mode,
                approvals_reviewer=approvals_reviewer,
            )
        )

    mcp = MCPServer(
        "CodexBridge",
        version="0.1.0",
        instructions=MCP_SERVER_INSTRUCTIONS,
        extensions=[apps],
    )
    if "read" in config.workflow_mcp_permissions:
        register_workflow_tools(mcp, config, lambda: runtime_holder["runtime"])
        register_workflow_task_tools(mcp, config, lambda: runtime_holder["runtime"])
    if {"read", "write", "execute"} & set(config.workflow_mcp_permissions):
        register_workflow_definition_tools(mcp, config, lambda: runtime_holder["runtime"])
        register_debug_tools(mcp, config, lambda: runtime_holder["runtime"])
        register_workflow_debug_control_tools(mcp, config, lambda: runtime_holder["runtime"])
    if "execute" in config.workflow_mcp_permissions:
        register_workflow_run_start_tool(mcp, config, lambda: runtime_holder["runtime"])
    files = FileTools(allowed_roots_registry)

    @mcp.tool()
    async def git_status(repo_path: str) -> dict[str, object]:
        """Read branch and staged, unstaged, and untracked status in an allowed repository."""
        return await _run_sync_tool(
            lambda: run_git_status(repo_path, allowed_roots=allowed_roots_registry.snapshot.roots)
        )

    @mcp.tool()
    async def git_diff(
        repo_path: str, staged: bool = False, path: str | None = None
    ) -> dict[str, object]:
        """Read a bounded tracked-file Git diff without including untracked file contents."""
        return await _run_sync_tool(
            lambda: run_git_diff(
                repo_path,
                staged=staged,
                path=path,
                allowed_roots=allowed_roots_registry.snapshot.roots,
            )
        )

    @mcp.tool()
    async def file_put(filename: str, content: str) -> dict[str, object]:
        """Write one new UTF-8 file into the explicitly configured inbox."""
        return await _run_sync_tool(
            lambda: put_file(
                filename,
                content,
                inbox_dir=config.file_put_dir,
                allowed_roots=allowed_roots_registry.snapshot.roots,
            )
        )

    @mcp.tool()
    async def codex_targets() -> dict[str, Any]:
        """List configured execution machines and their current availability."""
        return await execution_router.target_list()

    @mcp.tool()
    async def command_execute_probe() -> dict[str, Any]:
        """Run the fixed, read-only `git --version` probe without invoking Codex."""
        return await _run_fixed_command_probe()

    @mcp.tool()
    async def file_read(
        path: str, start_line: int | None = None, max_lines: int | None = None
    ) -> dict[str, object]:
        """Read bounded UTF-8 text from a file inside configured allowed roots."""
        return await _run_sync_tool(
            lambda: files.file_read(path, start_line=start_line, max_lines=max_lines)
        )

    @mcp.tool()
    async def directory_list(path: str) -> dict[str, object]:
        """List a bounded set of immediate children inside configured allowed roots."""
        return await _run_sync_tool(lambda: files.directory_list(path))

    @mcp.tool()
    async def file_search(
        root: str,
        query: str,
        mode: Literal["name", "content"],
        max_results: int | None = None,
    ) -> dict[str, object]:
        """Search bounded allowed-root paths by name or UTF-8 text content."""
        return await _run_sync_tool(
            lambda: files.file_search(root, query, mode, max_results=max_results)
        )

    @mcp.tool()
    async def mcp_tasks_probe(ctx: Context) -> dict[str, Any]:
        """Report the MCP client protocol and advertised Tasks capabilities."""
        capabilities = ctx.session.client_capabilities
        capabilities_json = (
            capabilities.model_dump(
                by_alias=True,
                mode="json",
                exclude_none=True,
            )
            if capabilities is not None
            else None
        )

        extensions = (
            capabilities_json.get("extensions", {}) if capabilities_json is not None else {}
        )

        return {
            "protocol_version": ctx.session.protocol_version,
            "tasks_extension_id": "io.modelcontextprotocol/tasks",
            "tasks_extension_advertised": ("io.modelcontextprotocol/tasks" in extensions),
            "legacy_tasks_capability_advertised": (
                capabilities_json is not None and capabilities_json.get("tasks") is not None
            ),
            "client_capabilities": capabilities_json,
        }

    @mcp.tool()
    async def mcp_long_wait_probe(seconds: int = 30) -> dict[str, Any]:
        """Wait inside one MCP tool call without invoking Codex, then return completion."""
        if seconds < 1 or seconds > 600:
            raise ValueError("seconds must be between 1 and 600")

        loop = asyncio.get_running_loop()
        started_at = loop.time()

        await asyncio.sleep(seconds)

        elapsed_seconds = loop.time() - started_at

        return {
            "status": "completed",
            "requested_seconds": seconds,
            "elapsed_seconds": round(elapsed_seconds, 3),
            "codex_invoked": False,
            "probe": "mcp_long_wait_probe",
        }

    @mcp.tool()
    async def mcp_long_wait_progress_probe(
        seconds: int = 120,
        interval_seconds: int = 20,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Wait while periodically reporting MCP progress, without invoking Codex."""
        if seconds < 1 or seconds > 600:
            raise ValueError("seconds must be between 1 and 600")
        if interval_seconds < 1 or interval_seconds > 60:
            raise ValueError("interval_seconds must be between 1 and 60")
        if ctx is None:
            raise RuntimeError("MCP Context was not injected")

        meta = ctx.request_context.meta
        progress_token = meta.get("progress_token") if isinstance(meta, dict) else None
        progress_token_present = progress_token is not None

        loop = asyncio.get_running_loop()
        started_at = loop.time()
        notifications_attempted = 0

        # 最初の通知も試す。progress token がない場合、SDK側では no-op。
        await ctx.report_progress(
            0.0,
            float(seconds),
            "Long-wait progress probe started",
        )
        notifications_attempted += 1

        elapsed_target = 0

        while elapsed_target < seconds:
            sleep_seconds = min(interval_seconds, seconds - elapsed_target)
            await asyncio.sleep(sleep_seconds)
            elapsed_target += sleep_seconds

            await ctx.report_progress(
                float(elapsed_target),
                float(seconds),
                f"Long-wait progress probe: {elapsed_target}/{seconds}s",
            )
            notifications_attempted += 1

        elapsed_seconds = loop.time() - started_at

        return {
            "status": "completed",
            "probe": "mcp_long_wait_progress_probe",
            "requested_seconds": seconds,
            "interval_seconds": interval_seconds,
            "elapsed_seconds": round(elapsed_seconds, 3),
            "progress_token_present": progress_token_present,
            "progress_token_type": (
                type(progress_token).__name__ if progress_token_present else None
            ),
            "notifications_attempted": notifications_attempted,
            "codex_invoked": False,
        }

    @mcp.tool()
    async def mcp_progress_token_probe(ctx: Context) -> dict[str, Any]:
        """Report safe request and client capability details without metadata values."""
        meta = ctx.request_context.meta
        progress_token = meta.get("progress_token") if isinstance(meta, dict) else None
        raw_client_info = (
            meta.get("io.modelcontextprotocol/clientInfo") if isinstance(meta, dict) else None
        )
        client_info = None
        if isinstance(raw_client_info, Mapping):
            client_name = raw_client_info.get("name")
            client_version = raw_client_info.get("version")
            if isinstance(client_name, str) and isinstance(client_version, str):
                client_info = {"name": client_name, "version": client_version}
        capabilities = ctx.session.client_capabilities
        capabilities_json = (
            capabilities.model_dump(
                by_alias=True,
                mode="json",
                exclude_none=True,
            )
            if capabilities is not None
            else None
        )
        locale = meta.get("locale") if isinstance(meta, dict) else None
        timezone = meta.get("timezone") if isinstance(meta, dict) else None
        timezone_offset_minutes = (
            meta.get("timezone_offset_minutes") if isinstance(meta, dict) else None
        )

        return {
            "probe": "mcp_progress_token_probe",
            "progress_token_present": progress_token is not None,
            "progress_token_type": (
                type(progress_token).__name__ if progress_token is not None else None
            ),
            "request_meta_keys": sorted(str(key) for key in meta.keys())
            if isinstance(meta, dict)
            else [],
            "protocol_version": ctx.protocol_version,
            "client_info": client_info,
            "client_capabilities": capabilities_json,
            "locale": locale if isinstance(locale, str) else None,
            "timezone": timezone if isinstance(timezone, str) else None,
            "timezone_offset_minutes": (
                timezone_offset_minutes if type(timezone_offset_minutes) is int else None
            ),
            "codex_invoked": False,
        }

    @mcp.tool()
    async def mcp_request_headers_probe(ctx: Context) -> dict[str, Any]:
        """Report allowlisted MCP routing headers without exposing other headers."""
        max_header_value_length = 128

        def safe_header_value(value: object) -> str | None:
            if not isinstance(value, str):
                return None
            if len(value) > max_header_value_length or not value.isprintable():
                return None
            return value

        header_values: dict[str, str | None] = {
            "mcp-protocol-version": None,
            "mcp-method": None,
            "mcp-name": None,
        }
        present_headers: set[str] = set()
        mcp_session_id_present = False
        transport_request_available = False

        try:
            request = ctx.request_context.request
            headers = getattr(request, "headers", None)
            if isinstance(headers, Mapping):
                try:
                    for name, value in headers.items():
                        if not isinstance(name, str):
                            continue
                        normalized_name = name.lower()
                        if normalized_name == "mcp-session-id":
                            mcp_session_id_present = True
                        elif normalized_name in header_values:
                            present_headers.add(normalized_name)
                            header_values[normalized_name] = safe_header_value(value)
                    transport_request_available = True
                except Exception:
                    header_values = {name: None for name in header_values}
                    present_headers.clear()
                    mcp_session_id_present = False
        except Exception:
            pass

        try:
            protocol_version_from_context = safe_header_value(ctx.protocol_version)
        except Exception:
            protocol_version_from_context = None

        protocol_header = header_values["mcp-protocol-version"]
        method_header = header_values["mcp-method"]
        name_header = header_values["mcp-name"]

        return {
            "probe": "mcp_request_headers_probe",
            "transport_request_available": transport_request_available,
            "mcp_protocol_version_header": protocol_header,
            "mcp_method_header": method_header,
            "mcp_name_header": name_header,
            "mcp_session_id_present": mcp_session_id_present,
            "protocol_version_from_context": protocol_version_from_context,
            "protocol_version_matches_context": (
                protocol_header == protocol_version_from_context
                if "mcp-protocol-version" in present_headers
                and protocol_version_from_context is not None
                else None
            ),
            "method_matches_tools_call": (
                method_header == "tools/call" if "mcp-method" in present_headers else None
            ),
            "name_matches_probe": (
                name_header == "mcp_request_headers_probe"
                if "mcp-name" in present_headers
                else None
            ),
            "codex_invoked": False,
        }

    @mcp.tool()
    async def codex_start(
        cwd: str,
        prompt: str,
        target_id: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox_mode: SandboxMode | None = None,
        approvals_reviewer: ApprovalsReviewer = "auto_review",
        title: str | None = None,
    ) -> dict[str, Any]:
        """Start a Codex thread; approvals_reviewer is auto_review by default or user."""
        return await _run_tool(
            lambda: execution_router.codex_start(
                cwd,
                prompt,
                target_id,
                model,
                reasoning_effort,
                sandbox_mode=sandbox_mode,
                approvals_reviewer=approvals_reviewer,
                title=title,
            )
        )

    @mcp.tool()
    async def codex_continue(thread_id: str, prompt: str) -> dict[str, Any]:
        """Start a new turn on an existing Codex thread, resuming the thread when needed."""
        return await _run_tool(lambda: execution_router.codex_continue(thread_id, prompt))

    @mcp.tool()
    async def codex_wait(
        thread_id: str, turn_id: str, timeout_seconds: float | None = None
    ) -> dict[str, Any]:
        """Long-poll a Codex turn for a bounded duration; return immediately on terminal
        or intervention state, otherwise return the current in_progress snapshot on
        timeout."""
        return await _run_tool(
            lambda: execution_router.codex_wait(thread_id, turn_id, timeout_seconds)
        )

    @mcp.tool()
    async def codex_steer(thread_id: str, turn_id: str, prompt: str) -> dict[str, Any]:
        """Send additional input to the expected active Codex turn."""
        return await _run_tool(lambda: execution_router.codex_steer(thread_id, turn_id, prompt))

    @mcp.tool()
    async def codex_approval(request_id: int | str, decision: ApprovalDecision) -> dict[str, Any]:
        """Resolve one pending Codex command, file, or permission approval request."""
        return await _run_tool(lambda: execution_router.codex_approval(request_id, decision))

    @mcp.tool()
    async def codex_user_input(
        request_id: int | str, answers: dict[str, list[str]]
    ) -> dict[str, Any]:
        """Resolve one pending Codex user-input request by exact question IDs."""
        return await _run_tool(lambda: execution_router.codex_user_input(request_id, answers))

    @mcp.tool()
    async def codex_interrupt(thread_id: str, turn_id: str) -> dict[str, Any]:
        """Request interruption of a running Codex turn."""
        return await _run_tool(lambda: execution_router.codex_interrupt(thread_id, turn_id))

    @mcp.tool()
    async def codex_threads(
        thread_id: str | None = None,
        target_id: str | None = None,
        include_history: bool = False,
        limit: Annotated[
            int,
            Field(
                description=(
                    "For local running_only=true, this accepted 1-100 value does not cap rows; "
                    "up to 100 native, 100 Native Task, and 100 Workflow roots may be returned. "
                    "Potential overflow is reported without pagination."
                ),
            ),
        ] = 20,
        cursor: str | None = None,
        running_only: bool = False,
    ) -> dict[str, Any]:
        """List native Codex threads, optionally returning all locally observed running rows.

        For the local target, running_only ignores limit as a page size, returns up to 100 rows
        per category (300 total), and reports possible overflow without a next cursor. Remote
        targets retain their upstream pagination behavior. Paginated thread history uses bounded
        turn and item pages; next_cursor is for turns, while each turn may include
        items_next_cursor and items_truncated. Pass a paginated-history next_cursor back unchanged
        to load the next turn page.
        """
        upstream_cursor = (
            _decode_mcp_history_cursor(cursor)
            if thread_id is not None and include_history
            else cursor
        )
        result = await _run_tool(
            lambda: execution_router.codex_threads(
                thread_id,
                target_id=target_id,
                include_history=include_history,
                limit=limit,
                cursor=upstream_cursor,
                running_only=running_only,
            )
        )
        if thread_id is not None and include_history and not running_only:
            return _encode_paginated_thread_history_cursors(result)
        return result

    @mcp.tool()
    async def codex_status(
        thread_id: str, turn_id: str | None = None, activity_limit: int = 20
    ) -> dict[str, Any]:
        """Return the current safe state and recent activities for a native Codex turn."""
        return await _run_tool(
            lambda: execution_router.codex_status(thread_id, turn_id, activity_limit)
        )

    @mcp.tool()
    async def codex_final_answer(
        thread_id: str,
        turn_id: str,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        """Return one confirmed final-answer item for the exact completed thread turn."""
        return await _run_tool(
            lambda: execution_router.codex_final_answer(thread_id, turn_id, target_id)
        )

    remote_provider = RemoteMcpProvider(
        config.github_mcp,
        shutdown_timeout=config.shutdown_grace_seconds,
    )
    router = ToolRouter(mcp, remote_provider)
    wire_server = LowLevelServer(
        "CodexBridge",
        version="0.1.0",
        instructions=MCP_SERVER_INSTRUCTIONS,
        on_list_tools=router.list_tools,
        on_call_tool=router.call_tool,
        on_list_resources=mcp._handle_list_resources,
        on_read_resource=mcp._handle_read_resource,
    )
    wire_server.extensions.update(mcp._lowlevel_server.extensions)

    mcp_events: McpEventsAdapter | None = None
    local_target_id = next(target.id for target in config.targets if target.kind == "local")
    if config.mcp_events.enabled:

        def event_bridge() -> Bridge | None:
            runtime = runtime_holder["runtime"]
            return runtime.bridge if runtime is not None else None

        mcp_events = McpEventsAdapter(
            config.mcp_events,
            event_bridge,
            local_target_id,
            virtual_target_validator=execution_router.validate_virtual_target,
        )
        mcp_events.register(wire_server)

        def publish_virtual_terminal(thread_id: str, turn_id: str, status: str) -> None:
            if mcp_events is not None:
                mcp_events.publish_terminal(local_target_id, thread_id, turn_id, status)

        execution_router.set_terminal_publisher(publish_virtual_terminal)

    security = _transport_security(config)
    transport_app = wire_server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=security,
        host=config.host,
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        lifecycle_state.update("starting")
        app.state.lifespan_failure = None
        log_event("bridge.lifespan.start", state="starting", process_id=os.getpid())
        observer_started = False
        ready = False
        outer_error: BaseException | None = None
        try:
            observer.server_start()
            observer_started = True
            async with wire_server.session_manager.run():
                router_start_attempted = False
                mcp_events_start_attempted = False
                runtime_start_attempted = False
                execution_router_start_attempted = False
                try:
                    runtime: RuntimeLike
                    if runtime_factory is None:
                        runtime = build_runtime(
                            config,
                            shutdown_callback=shutdown_callback,
                            lifecycle_state=lifecycle_state,
                            allowed_roots_registry=allowed_roots_registry,
                            allowed_roots_manager=allowed_roots_manager,
                            observability=observer,
                        )
                    else:
                        runtime = runtime_factory(config)
                    runtime_holder["runtime"] = runtime
                    app.state.runtime = runtime
                    app.state.bridge = runtime.bridge

                    router_start_attempted = True
                    await router.start()
                    if mcp_events is not None:
                        mcp_events_start_attempted = True
                        await mcp_events.start()
                        native_tasks = getattr(runtime, "native_task_registry", None)
                        set_terminal_publisher = getattr(
                            native_tasks, "set_terminal_publisher", None
                        )
                        if callable(set_terminal_publisher):
                            set_terminal_publisher(publish_virtual_terminal)
                        workflow_service = getattr(runtime, "workflow_service", None)
                        set_workflow_terminal_publisher = getattr(
                            workflow_service, "set_terminal_publisher", None
                        )
                        if callable(set_workflow_terminal_publisher):
                            set_workflow_terminal_publisher(publish_virtual_terminal)
                        set_event_publisher = getattr(runtime.bridge, "set_event_publisher", None)
                        if callable(set_event_publisher):
                            set_event_publisher(
                                mcp_events.publish_terminal,
                                target_id=local_target_id,
                            )
                    runtime_start_attempted = True
                    await runtime.start()
                    execution_router_start_attempted = True
                    await execution_router.start()
                    ready = True
                    lifecycle_state.update("ready")
                    log_event("bridge.lifespan.ready", state="ready", process_id=os.getpid())
                    yield
                    lifecycle_state.update("stopping")
                    log_event(
                        "bridge.lifespan.shutdown_begin",
                        state="normal",
                        process_id=os.getpid(),
                    )
                except BaseException as error:
                    report_lifespan_failure(app, "active" if ready else "startup", error)
                    raise
                finally:
                    with anyio.CancelScope(shield=True):
                        failure_before_cleanup = app.state.lifespan_failure
                        cleanup_error: BaseException | None = None

                        async def attempt_cleanup(
                            stage: str, operation: CleanupOperation, timeout: float
                        ) -> None:
                            nonlocal cleanup_error
                            _, error = await _run_cleanup_stage(stage, operation, timeout)
                            if error is not None:
                                cleanup_error = cleanup_error or error
                                report_lifespan_failure(app, "shutdown", error)

                        if mcp_events is not None and mcp_events_start_attempted:
                            await attempt_cleanup(
                                "lifespan.mcp_events",
                                mcp_events.stop,
                                config.shutdown_grace_seconds,
                            )
                        if execution_router_start_attempted:
                            await attempt_cleanup(
                                "lifespan.execution_router",
                                execution_router.close,
                                config.shutdown_grace_seconds,
                            )
                        if runtime_start_attempted:
                            manager = getattr(
                                runtime_holder.get("runtime"),
                                "workflow_manager",
                                None,
                            )
                            manager_budget_seconds = getattr(
                                manager,
                                "shutdown_budget_seconds",
                                workflow_manager_shutdown_budget(
                                    config.shutdown_grace_seconds
                                ).total_seconds,
                            )
                            await attempt_cleanup(
                                "lifespan.runtime",
                                runtime.shutdown,
                                _shutdown_budget(
                                    config,
                                    manager_budget_seconds=manager_budget_seconds,
                                ),
                            )
                        if router_start_attempted:
                            await attempt_cleanup(
                                "lifespan.tool_router",
                                router.shutdown,
                                config.shutdown_grace_seconds,
                            )

                        async def clear_runtime_state() -> None:
                            runtime_holder["runtime"] = None
                            app.state.runtime = None
                            app.state.bridge = None

                        await attempt_cleanup(
                            "lifespan.state_clear",
                            clear_runtime_state,
                            config.shutdown_grace_seconds,
                        )
                        if cleanup_error is not None and failure_before_cleanup is None:
                            raise cleanup_error
        except BaseException as error:
            outer_error = error
            if app.state.lifespan_failure is None:
                report_lifespan_failure(app, "active" if ready else "startup", error)
            raise
        finally:
            if observer_started:

                async def stop_observer() -> None:
                    observer.server_shutdown()

                _, observer_error = await _run_cleanup_stage(
                    "lifespan.observer",
                    stop_observer,
                    config.shutdown_grace_seconds,
                )
                if observer_error is not None:
                    report_lifespan_failure(app, "shutdown", observer_error)
                    if outer_error is None:
                        raise observer_error
            failed = app.state.lifespan_failure is not None
            lifecycle_state.update("failed" if failed else "stopped")
            log_event(
                "bridge.lifespan.end",
                state="failed" if failed else "normal",
                process_id=os.getpid(),
            )

    middleware = [Middleware(MCPObservabilityMiddleware, observer=observer)]
    middleware.append(
        Middleware(
            McpAuthMiddleware,
            token=config.mcp_token,
            cpp_token=config.cpp_mcp_token,
            lan_enabled=config.lan_enabled,
        )
    )
    if config.lan_enabled or config.cpp_mcp_token is not None:
        if config.allowed_origins:
            middleware.insert(
                1,
                Middleware(
                    CORSMiddleware,
                    allow_origins=[
                        origin for origin in config.allowed_origins if "*" not in origin
                    ],
                    allow_methods=["GET", "POST", "DELETE"],
                    allow_headers=[
                        "Authorization",
                        "Content-Type",
                        "Mcp-Session-Id",
                        "Mcp-Protocol-Version",
                        "Last-Event-ID",
                        "X-CodexBridge-Event-Auth",
                    ],
                    expose_headers=["Mcp-Session-Id", "Mcp-Protocol-Version"],
                ),
            )
    if config.mcp_events.enabled and config.mcp_events.local_auth_token is not None:
        middleware.append(
            Middleware(
                AuthenticationMiddleware,
                backend=LocalMcpEventsAuthenticationBackend(config.mcp_events.local_auth_token),
            )
        )

    app = Starlette(
        routes=[Mount("/", app=transport_app)],
        lifespan=lifespan,
        middleware=middleware,
    )
    app.state.mcp_server = mcp
    app.state.mcp_lowlevel_server = wire_server
    app.state.mcp_router = router
    app.state.execution_target_router = execution_router
    app.state.transport_security = security
    app.state.observability = observer
    app.state.mcp_events = mcp_events
    app.state.runtime = None
    app.state.bridge = None
    app.state.bridge_lifecycle = lifecycle_state
    app.state.lifespan_failure = None
    lifecycle_state.subscribe(lambda state: setattr(app.state, "lifespan_state", state))
    return app


async def run_server(config: BridgeConfig) -> None:
    import uvicorn

    configure_logging()
    config = prepare_config(config)
    controller = UvicornShutdownController()
    app = create_app(
        config,
        shutdown_callback=controller.request_shutdown,
        lifespan_failure_callback=controller.request_lifespan_failure,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.host,
            port=config.port,
            proxy_headers=False,
            timeout_graceful_shutdown=cast(Any, config.shutdown_grace_seconds),
            log_config=None,
        )
    )
    controller.bind(server)
    await server.serve()
    if controller.lifespan_failure is not None:
        phase, category = controller.lifespan_failure
        raise RuntimeError(f"Bridge lifespan failed during {phase} ({category})")
