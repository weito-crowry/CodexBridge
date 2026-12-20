from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import types

from codex_bridge.config import ExecutionTargetConfig
from codex_bridge.execution_targets import (
    _MAX_WORKFLOW_CHILD_ORIGINS,
    _REQUIRED_TARGET_TOOLS,
    ExecutionTargetClient,
    ExecutionTargetError,
    ExecutionTargetRouter,
    _extract_dict_result,
    _parse_request_handle,
    _request_handle,
)
from codex_bridge.final_answers import (
    MAX_FINAL_ANSWER_UTF16_CODE_UNITS,
    MAX_IDENTIFIER_UTF16_CODE_UNITS,
)
from codex_bridge.workflows.service import WorkflowService
from codex_bridge.workflows.workflow_child_origins import record_workflow_child_origins

LOCAL = ExecutionTargetConfig("main-pc", "Main PC", "local")
NOTEBOOK = ExecutionTargetConfig(
    "notebook", "Notebook PC", "remote", "https://notebook.example.test/mcp"
)
OTHER = ExecutionTargetConfig("other", "Other PC", "remote", "https://other.example.test/mcp")


class FakeBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.pending_requests: set[int | str] = set()

    def has_pending_request(self, request_id: int | str) -> bool:
        return request_id in self.pending_requests

    async def _call(self, name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((name, args, kwargs))
        return {
            "ok": True,
            "thread_id": args[0] if args and isinstance(args[0], str) else "native-local",
        }

    async def start(
        self,
        cwd: str,
        prompt: str,
        *,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox_mode: str | None = None,
        approvals_reviewer: str = "auto_review",
        title: str | None = None,
    ) -> dict[str, Any]:
        kwargs = {}
        if model is not None:
            kwargs["model"] = model
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        if sandbox_mode is not None:
            kwargs["sandbox_mode"] = sandbox_mode
        if title is not None:
            kwargs["title"] = title
        kwargs["approvals_reviewer"] = approvals_reviewer
        self.calls.append(("start", (cwd, prompt), kwargs))
        return {"ok": True, "thread_id": "native-local", "turn_id": "turn-local"}

    async def model_capabilities(self) -> dict[str, Any]:
        return {
            "models": [
                {
                    "model": "model-a",
                    "display_name": "Model A",
                    "description": None,
                    "reasoning_efforts": [{"id": "high", "description": None}],
                    "default_reasoning_effort": "high",
                }
            ],
            "defaults": {"model": "model-a", "reasoning_effort": "high"},
            "execution_modes": [
                {"id": "inherit", "display_name": "Default"},
                {"id": "danger-full-access", "display_name": "Full access"},
            ],
        }

    async def continue_thread(self, thread_id: str, prompt: str) -> dict[str, Any]:
        return await self._call("continue", thread_id, prompt)

    async def wait(self, thread_id: str, turn_id: str, timeout_seconds=None) -> dict[str, Any]:
        return await self._call("wait", thread_id, turn_id, timeout_seconds=timeout_seconds)

    async def steer(self, thread_id: str, turn_id: str, prompt: str) -> dict[str, Any]:
        return await self._call("steer", thread_id, turn_id, prompt)

    async def approve(self, request_id: int | str, decision: str) -> dict[str, Any]:
        return await self._call("approve", request_id, decision)

    async def answer_user_input(
        self, request_id: int | str, answers: dict[str, list[str]]
    ) -> dict[str, Any]:
        return await self._call("answer", request_id, answers)

    async def interrupt(self, thread_id: str, turn_id: str) -> dict[str, Any]:
        return await self._call("interrupt", thread_id, turn_id)

    async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("threads", (thread_id,), kwargs))
        if thread_id:
            return {"thread": {"id": thread_id}}
        return {"threads": [{"id": "native-local"}], "next_cursor": "local-cursor"}

    async def status(self, thread_id: str, turn_id=None, activity_limit=20) -> dict[str, Any]:
        return await self._call("status", thread_id, turn_id, activity_limit=activity_limit)

    def final_answer(self, thread_id: str, turn_id: str) -> dict[str, Any]:
        self.calls.append(("final_answer", (thread_id, turn_id), {}))
        return {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "status": "retrieved",
            "source": "app_server.item/completed.agentMessage.phase=final_answer",
            "item_id": "item-final",
            "text": "synthetic answer",
        }


class FakeRemote:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.response = response or {"ok": True, "thread_id": "native-remote"}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.available = True
        self.error: Exception | None = None
        self.supported_tools: set[str] = set()
        self.leaf_target_id = "leaf-local"

    async def start(self) -> None:
        if self.error:
            raise self.error

    async def close(self) -> None:
        return None

    async def probe(self) -> bool:
        return self.available and self.error is None

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if self.error:
            raise self.error
        return self.response

    def supports_tool(self, name: str) -> bool:
        return name in self.supported_tools

    async def setup_capabilities(self) -> dict[str, Any]:
        return await self.call_tool("codex_setup_capabilities", {"target_id": "local"})


def make_router(*targets: ExecutionTargetConfig, response=None):
    local = FakeBridge()
    remotes = {target.id: FakeRemote(response) for target in targets if target.kind == "remote"}
    return ExecutionTargetRouter(targets, lambda: local, remote_clients=remotes), local, remotes


@pytest.mark.asyncio
async def test_local_final_answer_is_bound_to_resolved_target_thread_and_turn() -> None:
    router, bridge, _ = make_router(LOCAL)

    result = await router.codex_final_answer("native-thread", "native-turn")

    assert bridge.calls == [("final_answer", ("native-thread", "native-turn"), {})]
    assert result["target_id"] == LOCAL.id
    assert result["thread_id"] == "native-thread"
    assert result["turn_id"] == "native-turn"
    assert result["status"] == "retrieved"
    assert len(result["text"]) == len("synthetic answer")


@pytest.mark.asyncio
async def test_remote_final_answer_without_explicit_tool_support_is_not_forwarded() -> None:
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK)

    result = await router.codex_final_answer(
        f"{NOTEBOOK.id}::native-remote", "turn-remote", target_id=NOTEBOOK.id
    )

    assert result["target_id"] == NOTEBOOK.id
    assert result["thread_id"] == f"{NOTEBOOK.id}::native-remote"
    assert result["turn_id"] == "turn-remote"
    assert result["status"] == "unavailable"
    assert result["reason"] == "remote_tool_unsupported"
    assert "text" not in result
    assert remotes[NOTEBOOK.id].calls == []
    assert bridge.calls == []


@pytest.mark.asyncio
async def test_remote_final_answer_forwards_only_explicitly_supported_tool() -> None:
    response = {
        "target_id": "leaf-local",
        "thread_id": "native-remote",
        "turn_id": "turn-remote",
        "status": "retrieved",
        "source": "app_server.item/completed.agentMessage.phase=final_answer",
        "item_id": "item-final",
        "text": "synthetic answer",
    }
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK, response=response)
    remotes[NOTEBOOK.id].supported_tools.add("codex_final_answer")

    result = await router.codex_final_answer(
        f"{NOTEBOOK.id}::native-remote", "turn-remote", target_id=NOTEBOOK.id
    )

    assert remotes[NOTEBOOK.id].calls == [
        (
            "codex_final_answer",
            {
                "thread_id": "native-remote",
                "turn_id": "turn-remote",
                "target_id": "leaf-local",
            },
        )
    ]
    assert result["target_id"] == NOTEBOOK.id
    assert result["thread_id"] == f"{NOTEBOOK.id}::native-remote"
    assert result["turn_id"] == "turn-remote"
    assert result["status"] == "retrieved"
    assert bridge.calls == []


@pytest.mark.asyncio
async def test_remote_mismatched_response_identity_is_incomplete_without_text() -> None:
    response = {
        "target_id": "leaf-local",
        "thread_id": "another-thread",
        "turn_id": "turn-remote",
        "status": "retrieved",
        "source": "app_server.item/completed.agentMessage.phase=final_answer",
        "text": "must not escape",
    }
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK, response=response)
    remotes[NOTEBOOK.id].supported_tools.add("codex_final_answer")

    result = await router.codex_final_answer(
        f"{NOTEBOOK.id}::native-remote", "turn-remote", target_id=NOTEBOOK.id
    )

    assert result["target_id"] == NOTEBOOK.id
    assert result["thread_id"] == f"{NOTEBOOK.id}::native-remote"
    assert result["turn_id"] == "turn-remote"
    assert result["status"] == "incomplete"
    assert result["reason"] == "remote_response_identity_mismatch"
    assert "text" not in result
    assert bridge.calls == []


@pytest.mark.asyncio
async def test_remote_mismatched_target_identity_is_incomplete_without_text() -> None:
    response = {
        "target_id": "another-leaf",
        "thread_id": "native-remote",
        "turn_id": "turn-remote",
        "status": "retrieved",
        "source": "app_server.item/completed.agentMessage.phase=final_answer",
        "item_id": "item-final",
        "text": "must not escape",
    }
    router, _bridge, remotes = make_router(LOCAL, NOTEBOOK, response=response)
    remotes[NOTEBOOK.id].supported_tools.add("codex_final_answer")

    result = await router.codex_final_answer(
        f"{NOTEBOOK.id}::native-remote", "turn-remote", target_id=NOTEBOOK.id
    )

    assert result["status"] == "incomplete"
    assert result["reason"] == "remote_response_identity_mismatch"
    assert result["target_id"] == NOTEBOOK.id
    assert result["thread_id"] == f"{NOTEBOOK.id}::native-remote"
    assert "text" not in result


@pytest.mark.asyncio
async def test_remote_oversized_response_text_is_rejected_without_echo() -> None:
    response = {
        "target_id": "leaf-local",
        "thread_id": "native-remote",
        "turn_id": "turn-remote",
        "status": "retrieved",
        "source": "app_server.item/completed.agentMessage.phase=final_answer",
        "item_id": "item-final",
        "text": "x" * (MAX_FINAL_ANSWER_UTF16_CODE_UNITS + 1),
    }
    router, _bridge, remotes = make_router(LOCAL, NOTEBOOK, response=response)
    remotes[NOTEBOOK.id].supported_tools.add("codex_final_answer")

    result = await router.codex_final_answer(
        f"{NOTEBOOK.id}::native-remote", "turn-remote", target_id=NOTEBOOK.id
    )

    assert result["status"] == "incomplete"
    assert result["reason"] == "remote_response_invalid"
    assert "text" not in result


@pytest.mark.asyncio
async def test_remote_malformed_status_is_rejected_without_echo() -> None:
    response = {
        "target_id": "leaf-local",
        "thread_id": "native-remote",
        "turn_id": "turn-remote",
        "status": {"unexpected": "shape"},
        "text": "must not escape",
    }
    router, _bridge, remotes = make_router(LOCAL, NOTEBOOK, response=response)
    remotes[NOTEBOOK.id].supported_tools.add("codex_final_answer")

    result = await router.codex_final_answer(
        f"{NOTEBOOK.id}::native-remote", "turn-remote", target_id=NOTEBOOK.id
    )

    assert result["status"] == "incomplete"
    assert result["reason"] == "remote_response_invalid"
    assert "text" not in result


@pytest.mark.asyncio
async def test_final_answer_rejects_malformed_thread_or_turn_ids_before_routing() -> None:
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK)

    with pytest.raises(ExecutionTargetError, match="thread_id or turn_id is malformed"):
        await router.codex_final_answer("../outside", "turn-remote")
    with pytest.raises(ExecutionTargetError, match="thread_id or turn_id is malformed"):
        await router.codex_final_answer("native-remote", "invalid/turn")

    assert bridge.calls == []
    assert remotes[NOTEBOOK.id].calls == []


@pytest.mark.asyncio
async def test_final_answer_rejects_overlong_target_id_before_routing() -> None:
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK)

    with pytest.raises(ExecutionTargetError, match="target_id is malformed"):
        await router.codex_final_answer(
            "native-thread", "native-turn", target_id="x" * (MAX_IDENTIFIER_UTF16_CODE_UNITS + 1)
        )

    assert bridge.calls == []
    assert remotes[NOTEBOOK.id].calls == []


@pytest.mark.asyncio
async def test_single_local_target_start_keeps_native_thread_id() -> None:
    router, bridge, _ = make_router(LOCAL)

    result = await router.codex_start("D:/repo", "do work")

    assert bridge.calls == [
        ("start", ("D:/repo", "do work"), {"approvals_reviewer": "auto_review"})
    ]
    assert result["thread_id"] == "native-local"
    assert result["native_thread_id"] == "native-local"
    assert result["target_id"] == "main-pc"


@pytest.mark.asyncio
async def test_local_start_forwards_explicit_title() -> None:
    router, bridge, _ = make_router(LOCAL)

    await router.codex_start("D:/repo", "do work", title="Research title")

    assert bridge.calls == [
        (
            "start",
            ("D:/repo", "do work"),
            {"title": "Research title", "approvals_reviewer": "auto_review"},
        )
    ]


@pytest.mark.asyncio
async def test_multiple_targets_require_explicit_target_selection() -> None:
    router, _, _ = make_router(LOCAL, NOTEBOOK)

    with pytest.raises(ExecutionTargetError, match="target_id is required"):
        await router.codex_start("Z:/remote-path", "prompt")


@pytest.mark.asyncio
async def test_remote_start_forwards_remote_cwd_and_routes_public_thread_id() -> None:
    remote = FakeRemote({"ok": True, "thread_id": "019abc", "turn_id": "turn-1"})
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    result = await router.codex_start("Z:/Notebook/repo", "prompt", "notebook")

    assert remote.calls == [
        (
            "codex_start",
            {
                "cwd": "Z:/Notebook/repo",
                "prompt": "prompt",
                "approvals_reviewer": "auto_review",
            },
        )
    ]
    assert result["thread_id"] == "notebook::019abc"
    assert result["native_thread_id"] == "019abc"
    assert result["target_id"] == "notebook"


@pytest.mark.asyncio
async def test_remote_start_forwards_explicit_title() -> None:
    remote = FakeRemote({"ok": True, "thread_id": "native-remote", "turn_id": "turn-1"})
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    await router.codex_start("Z:/Notebook/repo", "prompt", "notebook", title="Fix startup")

    assert remote.calls == [
        (
            "codex_start",
            {
                "cwd": "Z:/Notebook/repo",
                "prompt": "prompt",
                "approvals_reviewer": "auto_review",
                "title": "Fix startup",
            },
        )
    ]


@pytest.mark.asyncio
async def test_remote_start_forwards_confirmed_model_and_effort_with_metadata() -> None:
    class ConfiguredRemote(FakeRemote):
        async def setup_capabilities(self) -> dict[str, Any]:
            self.calls.append(("codex_setup_capabilities", {"target_id": "leaf-main"}))
            return {
                "models": [
                    {
                        "model": "model-a",
                        "display_name": "Model A",
                        "description": None,
                        "reasoning_efforts": [{"id": "high", "description": None}],
                        "default_reasoning_effort": "high",
                    }
                ],
                "defaults": {"model": "model-a", "reasoning_effort": "high"},
            }

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((name, arguments))
            return {"ok": True, "thread_id": "native-remote", "turn_id": "turn-1"}

    remote = ConfiguredRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    result = await router.codex_start(
        "Z:/Notebook/repo", "prompt", "notebook", model="model-a", reasoning_effort="high"
    )

    assert remote.calls == [
        ("codex_setup_capabilities", {"target_id": "leaf-main"}),
        (
            "codex_start",
            {
                "cwd": "Z:/Notebook/repo",
                "prompt": "prompt",
                "model": "model-a",
                "reasoning_effort": "high",
                "approvals_reviewer": "auto_review",
            },
        ),
    ]
    assert result["thread_id"] == "notebook::native-remote"
    assert result["execution_config"] == {
        "target_id": "notebook",
        "model": "model-a",
        "reasoning_effort": "high",
        "approvals_reviewer": "auto_review",
    }


@pytest.mark.asyncio
async def test_local_full_access_is_forwarded_and_reported_without_model() -> None:
    router, bridge, _ = make_router(LOCAL)

    result = await router.codex_start("D:/repo", "do work", sandbox_mode="danger-full-access")

    assert bridge.calls == [
        (
            "start",
            ("D:/repo", "do work"),
            {"sandbox_mode": "danger-full-access", "approvals_reviewer": "auto_review"},
        )
    ]
    assert result["execution_config"] == {
        "target_id": "main-pc",
        "model": None,
        "reasoning_effort": None,
        "sandbox_mode": "danger-full-access",
        "approvals_reviewer": "auto_review",
    }


@pytest.mark.asyncio
async def test_remote_full_access_is_forwarded_and_inherit_is_omitted() -> None:
    class FullAccessRemote(FakeRemote):
        async def setup_capabilities(self) -> dict[str, Any]:
            self.calls.append(("codex_setup_capabilities", {"target_id": "local"}))
            return {
                "models": [
                    {
                        "model": "model-a",
                        "display_name": "Model A",
                        "description": None,
                        "reasoning_efforts": [{"id": "high", "description": None}],
                        "default_reasoning_effort": "high",
                    }
                ],
                "defaults": {"model": "model-a", "reasoning_effort": "high"},
                "execution_modes": [
                    {"id": "inherit", "display_name": "Default"},
                    {"id": "danger-full-access", "display_name": "Full access"},
                ],
            }

    remote = FullAccessRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    full_access = await router.codex_start(
        "Z:/Notebook/repo", "prompt", "notebook", sandbox_mode="danger-full-access"
    )
    inherited = await router.codex_start(
        "Z:/Notebook/repo", "prompt", "notebook", sandbox_mode="inherit"
    )

    assert remote.calls == [
        ("codex_setup_capabilities", {"target_id": "local"}),
        (
            "codex_start",
            {
                "cwd": "Z:/Notebook/repo",
                "prompt": "prompt",
                "sandbox_mode": "danger-full-access",
                "approvals_reviewer": "auto_review",
            },
        ),
        (
            "codex_start",
            {
                "cwd": "Z:/Notebook/repo",
                "prompt": "prompt",
                "approvals_reviewer": "auto_review",
            },
        ),
    ]
    assert full_access["execution_config"]["sandbox_mode"] == "danger-full-access"
    assert full_access["execution_config"]["approvals_reviewer"] == "auto_review"
    assert inherited["execution_config"]["sandbox_mode"] == "inherit"
    assert inherited["execution_config"]["approvals_reviewer"] == "auto_review"


@pytest.mark.asyncio
async def test_setup_capabilities_returns_local_catalog_with_target_metadata() -> None:
    router, _, _ = make_router(LOCAL)

    result = await router.setup_capabilities("main-pc")

    assert result["target"] == {
        "id": "main-pc",
        "name": "Main PC",
        "kind": "local",
        "available": True,
    }
    assert result["models"][0]["model"] == "model-a"
    assert result["execution_modes"] == [
        {"id": "inherit", "display_name": "Default"},
        {"id": "danger-full-access", "display_name": "Full access"},
    ]
    assert "url" not in str(result)


@pytest.mark.asyncio
async def test_setup_capabilities_forwards_only_selected_remote_and_safely_degrades() -> None:
    offline = FakeRemote()
    online = FakeRemote(
        {
            "target": {"id": "remote-local", "available": True},
            "models": [],
            "defaults": {"model": None, "reasoning_effort": None},
            "error": {"code": "capabilities_unavailable", "message": "safe"},
        }
    )
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK, OTHER),
        lambda: FakeBridge(),
        remote_clients={"notebook": online, "other": offline},
    )

    result = await router.setup_capabilities("notebook")

    assert [call[0] for call in online.calls] == ["codex_setup_capabilities"]
    assert offline.calls == []
    assert result["target"]["id"] == "notebook"
    assert result["target"]["available"] is True
    assert result["models"] == []
    assert result["error"]["code"] == "capabilities_unavailable"
    assert "example.test" not in str(result)


@pytest.mark.asyncio
async def test_old_remote_without_setup_tool_stays_available_for_execution() -> None:
    class OldRemote(FakeRemote):
        async def setup_capabilities(self) -> dict[str, Any]:
            self.calls.append(("codex_setup_capabilities", {"target_id": "local"}))
            raise ExecutionTargetError("execution target returned an upstream tool error")

    old = OldRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": old}
    )

    result = await router.setup_capabilities("notebook")
    targets = await router.target_list()

    assert result["target"]["available"] is True
    assert result["error"]["code"] == "capabilities_unavailable"
    assert targets["targets"][1]["available"] is True
    assert old.calls[0][0] == "codex_setup_capabilities"


@pytest.mark.asyncio
async def test_remote_setup_call_uses_leaf_target_id_and_app_only_tool_call() -> None:
    class SetupSession:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
            self.calls.append((name, arguments))
            if name == "codex_targets":
                return types.CallToolResult(
                    content=[],
                    structured_content={
                        "targets": [{"id": "leaf-main", "available": True}],
                        "selection_required": False,
                    },
                )
            return types.CallToolResult(
                content=[],
                structured_content={
                    "target": {"id": "leaf-main", "available": True},
                    "models": [],
                    "defaults": {"model": None, "reasoning_effort": None},
                },
            )

    client = ExecutionTargetClient(NOTEBOOK)
    client._connected = True
    session = SetupSession()
    client._session = session

    result = await client.setup_capabilities()

    assert result["target"]["id"] == "leaf-main"
    assert session.calls == [
        ("codex_targets", {}),
        ("codex_setup_capabilities", {"target_id": "leaf-main"}),
    ]


@pytest.mark.asyncio
async def test_explicit_start_config_is_validated_and_added_to_result() -> None:
    router, bridge, _ = make_router(LOCAL)

    result = await router.codex_start(
        "D:/repo", "do work", "main-pc", model="model-a", reasoning_effort="high"
    )

    assert bridge.calls[0] == (
        "start",
        ("D:/repo", "do work"),
        {"model": "model-a", "reasoning_effort": "high", "approvals_reviewer": "auto_review"},
    )
    assert result["execution_config"] == {
        "target_id": "main-pc",
        "model": "model-a",
        "reasoning_effort": "high",
        "approvals_reviewer": "auto_review",
    }


@pytest.mark.asyncio
async def test_explicit_start_rejects_stale_model_or_effort_without_creating_thread() -> None:
    router, bridge, _ = make_router(LOCAL)

    with pytest.raises(ExecutionTargetError, match="selected model is no longer available"):
        await router.codex_start("D:/repo", "do work", "main-pc", model="stale")
    with pytest.raises(ExecutionTargetError, match="reasoning effort is not supported"):
        await router.codex_start(
            "D:/repo", "do work", "main-pc", model="model-a", reasoning_effort="low"
        )
    with pytest.raises(ExecutionTargetError, match="requires an explicit model"):
        await router.codex_start("D:/repo", "do work", "main-pc", reasoning_effort="high")

    assert bridge.calls == []


@pytest.mark.asyncio
async def test_confirm_setup_revalidates_unknown_unavailable_and_stale_selections() -> None:
    router, _, remotes = make_router(LOCAL, NOTEBOOK)
    with pytest.raises(ExecutionTargetError, match="unknown execution target"):
        await router.confirm_setup("missing", "model-a", "high")

    remotes["notebook"].available = False
    with pytest.raises(ExecutionTargetError, match="execution target is unavailable"):
        await router.confirm_setup("notebook", "model-a", "high")

    with pytest.raises(ExecutionTargetError, match="selected model is no longer available"):
        await router.confirm_setup("main-pc", "stale-model", "high")
    with pytest.raises(ExecutionTargetError, match="reasoning effort is not supported"):
        await router.confirm_setup("main-pc", "model-a", "low")


@pytest.mark.asyncio
async def test_confirm_setup_validates_and_returns_sandbox_mode() -> None:
    router, _, _ = make_router(LOCAL)

    result = await router.confirm_setup(
        "main-pc", "model-a", "high", sandbox_mode="danger-full-access"
    )

    assert result["selection"]["sandbox_mode"] == "danger-full-access"
    assert result["selection"]["approvals_reviewer"] == "auto_review"
    manual = await router.confirm_setup("main-pc", "model-a", "high", approvals_reviewer="user")
    assert manual["selection"]["approvals_reviewer"] == "user"
    with pytest.raises(ExecutionTargetError, match="sandbox_mode"):
        await router.confirm_setup("main-pc", "model-a", "high", sandbox_mode="unknown")


@pytest.mark.asyncio
async def test_confirm_setup_rejects_invalid_reviewer() -> None:
    router, _, _ = make_router(LOCAL)

    with pytest.raises(ExecutionTargetError, match="approvals_reviewer"):
        await router.confirm_setup(
            "main-pc", "model-a", "high", approvals_reviewer="guardian_subagent"
        )


@pytest.mark.asyncio
async def test_remote_start_forwards_manual_reviewer_without_retrying_unsupported_argument() -> (
    None
):
    class UnsupportedReviewerRemote(FakeRemote):
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((name, arguments))
            raise RuntimeError("unsupported approvals_reviewer")

    remote = UnsupportedReviewerRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    with pytest.raises(RuntimeError, match="unsupported approvals_reviewer"):
        await router.codex_start(
            "Z:/Notebook/repo", "prompt", "notebook", approvals_reviewer="user"
        )

    assert remote.calls == [
        (
            "codex_start",
            {
                "cwd": "Z:/Notebook/repo",
                "prompt": "prompt",
                "approvals_reviewer": "user",
            },
        )
    ]


@pytest.mark.asyncio
async def test_explicit_title_rejection_from_old_remote_is_visible_and_not_retried() -> None:
    class UnsupportedTitleRemote(FakeRemote):
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((name, arguments))
            raise ExecutionTargetError("execution target returned an upstream tool error")

    remote = UnsupportedTitleRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    with pytest.raises(ExecutionTargetError, match="upstream tool error"):
        await router.codex_start("Z:/Notebook/repo", "prompt", "notebook", title="Fix startup")

    assert remote.calls == [
        (
            "codex_start",
            {
                "cwd": "Z:/Notebook/repo",
                "prompt": "prompt",
                "approvals_reviewer": "auto_review",
                "title": "Fix startup",
            },
        )
    ]


@pytest.mark.asyncio
async def test_start_rejects_invalid_reviewer_before_target_call() -> None:
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK)

    with pytest.raises(ExecutionTargetError, match="approvals_reviewer"):
        await router.codex_start(
            "Z:/Notebook/repo", "prompt", "notebook", approvals_reviewer="guardian_subagent"
        )

    assert bridge.calls == []
    assert remotes["notebook"].calls == []


@pytest.mark.asyncio
async def test_old_remote_refuses_full_access_start() -> None:
    router, _, remotes = make_router(LOCAL, NOTEBOOK)

    with pytest.raises(ExecutionTargetError, match="sandbox_mode is not supported"):
        await router.codex_start(
            "Z:/Notebook/repo", "prompt", "notebook", sandbox_mode="danger-full-access"
        )

    assert [name for name, _ in remotes["notebook"].calls] == ["codex_setup_capabilities"]


@pytest.mark.asyncio
async def test_routed_thread_operations_keep_target_affinity() -> None:
    remote = FakeRemote({"ok": True, "thread_id": "native-remote"})
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK, OTHER), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    await router.codex_continue("notebook::native-remote", "continue")
    await router.codex_wait("notebook::native-remote", "turn-1", 8)
    await router.codex_steer("notebook::native-remote", "turn-1", "steer")
    await router.codex_interrupt("notebook::native-remote", "turn-1")
    await router.codex_status("notebook::native-remote", "turn-1", 9)

    assert [call[0] for call in remote.calls] == [
        "codex_continue",
        "codex_wait",
        "codex_steer",
        "codex_interrupt",
        "codex_status",
    ]
    assert all(call[1]["thread_id"] == "native-remote" for call in remote.calls)
    assert remote.calls[1][1]["timeout_seconds"] == 8


@pytest.mark.asyncio
async def test_native_codex_status_does_not_add_workflow_terminal_evidence() -> None:
    bridge = FakeBridge()
    router = ExecutionTargetRouter((LOCAL,), lambda: bridge)

    result = await router.codex_status("native-local", "turn-local")

    assert result["thread_id"] == "native-local"
    assert result["target_id"] == LOCAL.id
    assert "terminal_verified" not in result
    assert "terminal_evidence_source" not in result


@pytest.mark.asyncio
async def test_remote_failure_does_not_fallback_to_another_target() -> None:
    first = FakeRemote()
    second = FakeRemote()
    first.error = ExecutionTargetError("execution target is unavailable")
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK, OTHER),
        lambda: FakeBridge(),
        remote_clients={"notebook": first, "other": second},
    )

    with pytest.raises(ExecutionTargetError, match="unavailable"):
        await router.codex_status("notebook::native-id")

    assert not second.calls


@pytest.mark.asyncio
async def test_unknown_or_mismatched_routed_thread_target_is_rejected() -> None:
    router, _, _ = make_router(LOCAL, NOTEBOOK)

    with pytest.raises(ExecutionTargetError, match="unknown execution target"):
        await router.codex_status("unknown::native")
    with pytest.raises(ExecutionTargetError, match="does not match"):
        await router.codex_threads("notebook::native", target_id="main-pc")


@pytest.mark.asyncio
async def test_remote_thread_list_is_scoped_and_native_id_can_be_adopted() -> None:
    remote = FakeRemote({"threads": [{"id": "native-remote"}], "next_cursor": "remote-cursor"})
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    listing = await router.codex_threads(target_id="notebook", limit=137, cursor="remote-only")
    adopted = await router.codex_threads("native-existing", target_id="notebook")

    assert remote.calls[0][1]["cursor"] == "remote-only"
    assert remote.calls[0][1]["limit"] == 137
    assert listing["next_cursor"] == "remote-cursor"
    assert listing["threads"][0] == {
        "id": "notebook::native-remote",
        "native_thread_id": "native-remote",
        "target_id": "notebook",
    }
    assert remote.calls[1][1]["thread_id"] == "native-existing"
    assert adopted["threads"][0]["id"] == "notebook::native-remote"


@pytest.mark.asyncio
async def test_default_local_thread_list_keeps_original_bridge_arguments() -> None:
    router, bridge, _ = make_router(LOCAL)

    await router.codex_threads()

    assert bridge.calls == [
        ("threads", (None,), {"include_history": False, "limit": 20, "cursor": None})
    ]


@pytest.mark.parametrize("limit", [1, 20, 100])
@pytest.mark.asyncio
async def test_running_only_limit_is_not_a_page_size(limit: int) -> None:
    class CompleteBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            return {
                "threads": [{"id": f"active-{index}"} for index in range(25)],
                "next_cursor": None,
            }

    bridge = CompleteBridge()
    router = ExecutionTargetRouter((LOCAL,), lambda: bridge)

    result = await router.codex_threads(running_only=True, limit=limit)

    assert len(result["threads"]) == 25
    assert bridge.calls[0][2]["limit"] == 100
    assert result["overflow"] is False
    assert result["next_cursor"] is None


@pytest.mark.parametrize("limit", [0, 101])
@pytest.mark.asyncio
async def test_running_only_rejects_limit_outside_schema_range(limit: int) -> None:
    router, _bridge, _ = make_router(LOCAL)

    with pytest.raises(ExecutionTargetError, match="limit must be between 1 and 100"):
        await router.codex_threads(running_only=True, limit=limit)


@pytest.mark.parametrize("limit", [1, 20, 100])
@pytest.mark.asyncio
async def test_normal_thread_list_preserves_limit_and_cursor(limit: int) -> None:
    router, bridge, _ = make_router(LOCAL)

    await router.codex_threads(limit=limit, cursor="next-page")

    assert bridge.calls == [
        (
            "threads",
            (None,),
            {"include_history": False, "limit": limit, "cursor": "next-page"},
        )
    ]


@pytest.mark.asyncio
async def test_thread_list_requires_selection_when_multiple_targets_are_configured() -> None:
    router, _, _ = make_router(LOCAL, NOTEBOOK, OTHER)

    with pytest.raises(ExecutionTargetError, match="target_id is required"):
        await router.codex_threads()


@pytest.mark.parametrize("limit", [1, 20, 100])
@pytest.mark.asyncio
async def test_running_only_is_forwarded_to_remote_without_target_id(limit: int) -> None:
    remote = FakeRemote({"threads": [{"id": "active"}], "next_cursor": None})
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    result = await router.codex_threads(target_id="notebook", running_only=True, limit=limit)

    assert remote.calls == [
        (
            "codex_threads",
            {
                "thread_id": None,
                "include_history": False,
                "limit": limit,
                "cursor": None,
                "running_only": True,
            },
        )
    ]
    assert "target_id" not in remote.calls[0][1]
    assert result["threads"][0]["id"] == "notebook::active"
    assert result["threads"][0]["target_id"] == "notebook"
    assert result["next_cursor"] is None


@pytest.mark.asyncio
async def test_running_only_remote_list_does_not_merge_local_virtual_threads() -> None:
    class NativeTasks:
        async def list_running(self, *, limit: int) -> list[dict[str, Any]]:
            return [{"id": "codexbridge-native-task:v1:" + "a" * 32}]

    remote = FakeRemote({"threads": [{"id": "active"}], "next_cursor": None})
    runtime = type("Runtime", (), {"native_task_registry": NativeTasks()})()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK),
        lambda: FakeBridge(),
        remote_clients={"notebook": remote},
        runtime_lookup=lambda: runtime,
    )

    result = await router.codex_threads(target_id="notebook", running_only=True)

    assert [thread["id"] for thread in result["threads"]] == ["notebook::active"]


@pytest.mark.asyncio
async def test_running_only_preserves_native_rows_and_merges_old_virtual_roots() -> None:
    class LargeBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            iso_rows = [
                {"id": f"native-{index}", "updatedAt": "2026-12-16T00:00:00.000Z"}
                for index in range(24)
            ]
            iso_rows.extend(
                [
                    {"id": "native-iso", "updatedAt": "2026-12-17T05:00:00.000Z"},
                    {
                        "id": "native-unix",
                        "updatedAt": int(datetime(2026, 12, 17, 6, tzinfo=UTC).timestamp()),
                    },
                ]
            )
            return {
                "threads": iso_rows,
                "external_threads": [{"id": "native-0", "target_id": "remote"}],
                "next_cursor": None,
            }

    class NativeTasks:
        async def list_running(self, *, limit: int) -> list[dict[str, Any]]:
            assert limit == 101
            return [{"id": "codexbridge-native-task:v1:" + "a" * 32, "updatedAt": 1_797_474_000}]

    class Workflows:
        def __init__(self) -> None:
            self.limits: list[int] = []

        async def list_running_workflows(self, *, limit: int):
            self.limits.append(limit)
            return [
                SimpleNamespace(
                    status="running",
                    workflow_id="00000000-0000-4000-8000-000000000264",
                    run_id="run-" + "b" * 32,
                    created_at="2026-12-01T00:00:00.000Z",
                    updated_at="2026-12-17T04:00:00.000Z",
                    business_status=None,
                    jobs=(),
                )
            ]

    bridge = LargeBridge()
    workflows = Workflows()
    runtime = SimpleNamespace(native_task_registry=NativeTasks(), workflow_service=workflows)
    router = ExecutionTargetRouter((LOCAL,), lambda: bridge, runtime_lookup=lambda: runtime)

    result = await router.codex_threads(running_only=True)

    ids = [row["id"] for row in result["threads"]]
    assert len([row_id for row_id in ids if row_id.startswith("native-")]) == 26
    assert result["external_threads"] == [
        {"id": "native-0", "target_id": "main-pc", "native_thread_id": "native-0"}
    ]
    assert "codexbridge-workflow-run:v1:00000000-0000-4000-8000-000000000264" in ids
    assert ids.index("native-unix") < ids.index("native-iso")
    assert result["next_cursor"] is None
    assert result["truncated"] is False
    assert workflows.limits == [101]
    assert bridge.calls[0][2]["limit"] == 100


@pytest.mark.asyncio
async def test_running_only_keeps_virtual_root_when_native_category_is_full() -> None:
    class FullNativeBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            return {
                "threads": [{"id": f"native-{index}"} for index in range(101)],
                "next_cursor": None,
            }

    class Workflows:
        async def list_running_workflows(self, *, limit: int):
            assert limit == 101
            return [
                SimpleNamespace(
                    status="running",
                    workflow_id="00000000-0000-4000-8000-000000000264",
                    run_id="run-" + "b" * 32,
                    created_at="2026-12-01T00:00:00.000Z",
                    updated_at="2026-12-17T04:00:00.000Z",
                    business_status=None,
                    jobs=(),
                )
            ]

    bridge = FullNativeBridge()
    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: bridge,
        runtime_lookup=lambda: SimpleNamespace(workflow_service=Workflows()),
    )

    result = await router.codex_threads(running_only=True, limit=20)

    ids = [row["id"] for row in result["threads"]]
    workflow_id = "codexbridge-workflow-run:v1:00000000-0000-4000-8000-000000000264"
    assert sum(row_id.startswith("native-") for row_id in ids) == 100
    assert workflow_id in ids
    assert len(ids) == 101
    assert result["overflow"] is True
    assert result["next_cursor"] is None


@pytest.mark.asyncio
async def test_running_only_caps_each_virtual_category_and_detects_101st_candidate() -> None:
    class FullBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            return {
                "threads": [{"id": f"native-{index}"} for index in range(100)],
                "next_cursor": None,
            }

    class NativeTasks:
        async def list_running(self, *, limit: int) -> list[dict[str, Any]]:
            assert limit == 101
            return [{"id": f"codexbridge-native-task:v1:{index:032x}"} for index in range(101)]

    class Workflows:
        async def list_running_workflows(self, *, limit: int):
            assert limit == 101
            return [
                SimpleNamespace(
                    status="running",
                    workflow_id=f"00000000-0000-4000-8000-{index:012x}",
                    run_id=f"run-{index:032x}",
                    created_at="2026-12-01T00:00:00.000Z",
                    updated_at=f"2026-12-{1 + index % 16:02d}T04:00:00.000Z",
                    business_status=None,
                    jobs=(),
                )
                for index in range(101)
            ]

    bridge = FullBridge()
    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: bridge,
        runtime_lookup=lambda: SimpleNamespace(
            native_task_registry=NativeTasks(), workflow_service=Workflows()
        ),
    )

    result = await router.codex_threads(running_only=True, limit=1)

    ids = [row["id"] for row in result["threads"]]
    assert sum(thread_id.startswith("native-") for thread_id in ids) == 100
    assert (
        len([thread_id for thread_id in ids if thread_id.startswith("codexbridge-native-task:v1:")])
        == 100
    )
    assert (
        len(
            [thread_id for thread_id in ids if thread_id.startswith("codexbridge-workflow-run:v1:")]
        )
        == 100
    )
    assert len(ids) == 300
    assert result["overflow"] is True
    assert result["truncated"] is True
    assert result["overflow_reason"] == "running_threads_limit_reached"
    assert result["next_cursor"] is None


@pytest.mark.asyncio
async def test_running_only_marks_overflow_when_native_limit_is_reached() -> None:
    class FullBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            return {
                "threads": [
                    {"id": f"active-{index}", "updatedAt": 1_797_474_000} for index in range(100)
                ],
                "next_cursor": None,
            }

    bridge = FullBridge()
    router = ExecutionTargetRouter((LOCAL,), lambda: bridge)

    result = await router.codex_threads(running_only=True)

    assert len(result["threads"]) == 100
    assert result["truncated"] is True
    assert result["overflow"] is True
    assert result["overflow_reason"] == "running_threads_limit_reached"
    assert result["next_cursor"] is None


@pytest.mark.asyncio
async def test_default_remote_thread_list_omits_running_only_for_old_remote_compatibility() -> None:
    remote = FakeRemote({"threads": [], "next_cursor": None})
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    await router.codex_threads(target_id="notebook")

    assert "running_only" not in remote.calls[0][1]


@pytest.mark.asyncio
async def test_workflow_child_metadata_uses_exact_thread_turn_and_flows_to_status_wait() -> None:
    class ChildBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            rows = [
                {
                    "id": "shared-thread",
                    "current_execution": {
                        "state": "in_progress",
                        "turn_id": "turn-two",
                        "evidence": "live",
                    },
                    "last_turn": {
                        "turn_id": "turn-two",
                        "evidence": "live",
                        "needs_attention": False,
                    },
                },
                {"id": "ordinary-thread", "last_turn": {"turn_id": "ordinary-turn"}},
                {"id": "unknown-thread", "last_turn": {"turn_id": None}},
            ]
            if thread_id is not None:
                return {"thread": next(row for row in rows if row["id"] == thread_id)}
            return {"threads": rows, "next_cursor": "next-page"}

        async def status(self, thread_id: str, turn_id=None, activity_limit=20) -> dict[str, Any]:
            selected_turn_id = turn_id or "turn-two"
            latest_turn_id = "turn-two" if selected_turn_id == "turn-one" else selected_turn_id
            return {
                "thread_id": thread_id,
                "turn_id": selected_turn_id,
                "state": "in_progress",
                "current_execution": {
                    "turn_id": selected_turn_id,
                    "state": "in_progress",
                    "evidence": "live",
                },
                "last_turn": {
                    "turn_id": latest_turn_id,
                    "status": "in_progress",
                    "evidence": "live",
                    "needs_attention": False,
                },
                "needs_attention": False,
            }

        async def wait(self, thread_id: str, turn_id: str, timeout_seconds=None) -> dict[str, Any]:
            return {
                "thread_id": thread_id,
                "turn_id": turn_id,
                "state": "completed",
                "latest_agent_message": "finished",
            }

    class NativeTasks:
        async def list_running(self, *, limit: int) -> list[dict[str, Any]]:
            return [
                {
                    "id": "native-task-row",
                    "task_kind": "native_task",
                    "last_turn": {"turn_id": "turn-two"},
                }
            ]

    class Workflows:
        def __init__(self) -> None:
            self.list_calls: list[int] = []

        def cached_workflow_child_turns(self) -> tuple[tuple[str, ...], ...]:
            return (
                (
                    "shared-thread",
                    "turn-two",
                    "workflow-two",
                    "run-two",
                    "agent_invocation",
                    "invocation-two",
                ),
            )

        async def list_running_workflows(self, *, limit: int) -> list[SimpleNamespace]:
            self.list_calls.append(limit)
            return [
                SimpleNamespace(
                    workflow_id="workflow-one",
                    run_id="run-one",
                    status="running",
                    created_at="2026-12-01T00:00:00.000Z",
                    updated_at="2026-12-17T00:00:00.000Z",
                    business_status=None,
                    jobs=(
                        SimpleNamespace(
                            job_id="job-one",
                            task_identity="nodes.agent-one",
                            state="RUNNING",
                            thread_id="shared-thread",
                            turn_id="turn-one",
                        ),
                    ),
                ),
                SimpleNamespace(
                    workflow_id="workflow-two",
                    run_id="run-two",
                    status="running",
                    created_at="2026-12-02T00:00:00.000Z",
                    updated_at="2026-12-18T00:00:00.000Z",
                    business_status=None,
                    jobs=(
                        SimpleNamespace(
                            job_id="job-two",
                            task_identity="nodes.agent-two",
                            state="RUNNING",
                            thread_id="shared-thread",
                            turn_id="turn-two",
                        ),
                    ),
                ),
                SimpleNamespace(
                    workflow_id="workflow-three",
                    run_id="run-three",
                    status="needs_reconciliation",
                    created_at="2026-12-03T00:00:00.000Z",
                    updated_at="2026-12-19T00:00:00.000Z",
                    business_status=None,
                    jobs=(),
                    _execution_occupied=False,
                ),
            ]

    bridge = ChildBridge()
    workflows = Workflows()
    runtime = SimpleNamespace(native_task_registry=NativeTasks(), workflow_service=workflows)
    router = ExecutionTargetRouter((LOCAL,), lambda: bridge, runtime_lookup=lambda: runtime)

    running = await router.codex_threads(running_only=True)
    child = next(row for row in running["threads"] if row["id"] == "shared-thread")
    native_task = next(row for row in running["threads"] if row["id"] == "native-task-row")
    root = next(row for row in running["threads"] if row["task_kind"] == "workflow_root")
    ordinary = next(row for row in running["threads"] if row["id"] == "ordinary-thread")
    unknown = next(row for row in running["threads"] if row["id"] == "unknown-thread")

    assert child["task_kind"] == "workflow_child"
    assert child["parent_workflow_id"] == "workflow-two"
    assert child["parent_run_id"] == "run-two"
    assert native_task["task_kind"] == "native_task"
    assert root["task_kind"] == "workflow_root"
    assert "task_kind" not in ordinary
    assert "task_kind" not in unknown
    assert running["next_cursor"] is None
    assert all(
        row.get("current_execution", {}).get("workflow_id") != "workflow-three"
        for row in running["threads"]
    )

    normal = await router.codex_threads(limit=20, cursor="next-page")
    normal_child = next(row for row in normal["threads"] if row["id"] == "shared-thread")
    assert normal_child["parent_workflow_id"] == "workflow-two"
    assert normal["next_cursor"] == "next-page"
    assert workflows.list_calls == [101]

    status = await router.codex_status("shared-thread", "turn-one")
    waited = await router.codex_wait("shared-thread", "turn-two", timeout_seconds=0)
    assert status["current_execution"]["task_kind"] == "workflow_child"
    assert status["current_execution"]["parent_workflow_id"] == "workflow-one"
    assert status["current_execution"]["parent_run_id"] == "run-one"
    assert status["last_turn"]["task_kind"] == "workflow_child"
    assert status["last_turn"]["parent_workflow_id"] == "workflow-two"
    assert status["last_turn"]["parent_run_id"] == "run-two"
    assert status["current_execution"]["state"] == "in_progress"
    assert status["current_execution"]["evidence"] == "live"
    assert status["last_turn"]["needs_attention"] is False
    assert waited["state"] == "completed"
    assert waited["task_kind"] == "workflow_child"
    assert waited["parent_workflow_id"] == "workflow-two"
    assert waited["parent_run_id"] == "run-two"
    assert "current_execution" not in waited
    assert "last_turn" not in waited
    assert workflows.list_calls == [101]


@pytest.fixture(
    params=(
        ("normal", "thread-normal", "turn-normal", "workflow-normal", "run-normal"),
        ("business", "thread-business", "turn-business", "workflow-business", "run-business"),
        ("technical", "thread-technical", "turn-technical", "workflow-technical", "run-technical"),
    ),
    ids=("normal", "business", "technical"),
)
def issue_301_live_payload_case(request: Any) -> dict[str, Any]:
    name, thread_id, turn_id, workflow_id, run_id = request.param
    current_execution = {
        "state": "unknown",
        "evidence": "inferred",
        "source": "rollout_unmatched_start",
        "observed_at": "2026-12-18T12:30:37.363732+00:00",
        "reason": "execution_unconfirmed",
    }
    last_turn = {
        "turn_id": turn_id,
        "status": "completed",
        "observed_at": "2026-12-18T11:16:01.857Z",
        "reason": "completed",
        "category": "success",
        "evidence": "live",
        "needs_attention": False,
    }
    return {
        "name": name,
        "thread_id": thread_id,
        "turn_id": turn_id,
        "origin": (workflow_id, run_id),
        "threads": {
            "threads": [
                {
                    "id": thread_id,
                    "current_execution": deepcopy(current_execution),
                    "last_turn": deepcopy(last_turn),
                    "needs_attention": False,
                }
            ],
            "next_cursor": "next-page",
            "external_execution": {
                "state": "ready",
                "observed_at": "2026-12-18T12:30:37.363732+00:00",
                "source": "rollout_unmatched_start",
            },
            "external_threads": [],
            "target_id": "local",
        },
        "status": {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "state": "completed",
            "latest_agent_message": "Fixture completed",
            "current_execution": deepcopy(current_execution),
            "last_turn": deepcopy(last_turn),
        },
        "wait": {
            "thread_id": thread_id,
            "turn_id": turn_id,
            "state": "completed",
            "latest_agent_message": "Fixture completed",
            "target_id": "local",
        },
    }


@pytest.mark.asyncio
async def test_issue_301_live_payload_fixtures_project_exact_child_metadata(
    issue_301_live_payload_case: dict[str, Any],
) -> None:
    payload = issue_301_live_payload_case
    thread_id = payload["thread_id"]
    turn_id = payload["turn_id"]
    origin = payload["origin"]

    class CapturedBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            if thread_id is None:
                return deepcopy(payload["threads"])
            row = deepcopy(payload["threads"]["threads"][0])
            return {"thread": row}

        async def status(
            self, thread_id: str, turn_id: str | None = None, activity_limit: int = 20
        ) -> dict[str, Any]:
            self.calls.append(("status", (thread_id, turn_id), {"activity_limit": activity_limit}))
            return deepcopy(payload["status"])

        async def wait(
            self, thread_id: str, turn_id: str, timeout_seconds: float | None = None
        ) -> dict[str, Any]:
            self.calls.append(("wait", (thread_id, turn_id), {"timeout_seconds": timeout_seconds}))
            return deepcopy(payload["wait"])

    class WorkflowOrigins:
        def __init__(self) -> None:
            self.lookup_calls: list[tuple[tuple[str, str], ...]] = []

        def cached_workflow_child_turns(self) -> tuple[tuple[str, ...], ...]:
            return ()

        async def lookup_workflow_child_origins(
            self, pairs: tuple[tuple[str, str], ...]
        ) -> dict[tuple[str, str], tuple[str, str]]:
            self.lookup_calls.append(pairs)
            return {(thread_id, turn_id): origin}

    service = WorkflowOrigins()
    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: CapturedBridge(),
        runtime_lookup=lambda: SimpleNamespace(workflow_service=service),
    )

    listed = await router.codex_threads(limit=100)
    row = listed["threads"][0]
    assert row["task_kind"] == "workflow_child"
    assert (row["parent_workflow_id"], row["parent_run_id"]) == origin
    assert row["current_execution"]["state"] == "unknown"
    assert "task_kind" not in row["current_execution"]
    assert row["last_turn"]["category"] == "success"
    assert row["last_turn"]["turn_id"] == turn_id
    assert listed["next_cursor"] == "next-page"
    assert listed["external_execution"]["state"] == "ready"
    assert listed["external_threads"] == []

    status = await router.codex_status(thread_id, turn_id)
    assert status["task_kind"] == "workflow_child"
    assert (status["parent_workflow_id"], status["parent_run_id"]) == origin
    assert status["state"] == "completed"
    assert status["current_execution"]["state"] == "unknown"
    assert "task_kind" not in status["current_execution"]
    assert status["last_turn"]["parent_run_id"] == origin[1]

    waited = await router.codex_wait(thread_id, turn_id, timeout_seconds=0)
    assert waited["task_kind"] == "workflow_child"
    assert (waited["parent_workflow_id"], waited["parent_run_id"]) == origin
    assert "current_execution" not in waited
    assert "last_turn" not in waited
    assert len(service.lookup_calls) == 3


@pytest.mark.asyncio
async def test_unknown_execution_uses_exact_turn_and_keeps_other_or_missing_turns_nested() -> None:
    rows = [
        {
            "id": "same-turn-thread",
            "current_execution": {
                "state": "unknown",
                "turn_id": "same-turn",
                "source": "rollout_unmatched_start",
            },
            "last_turn": {"turn_id": "same-turn", "status": "completed"},
        },
        {
            "id": "different-turn-thread",
            "current_execution": {
                "state": "unknown",
                "turn_id": "current-turn",
                "source": "rollout_unmatched_start",
            },
            "last_turn": {"turn_id": "last-turn", "status": "completed"},
        },
        {
            "id": "missing-turn-thread",
            "current_execution": {
                "state": "unknown",
                "source": "rollout_unmatched_start",
            },
            "last_turn": {"turn_id": "missing-turn-last", "status": "completed"},
        },
    ]

    class UnknownBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            return {
                "threads": deepcopy(rows),
                "next_cursor": None,
                "external_execution": {"state": "stale", "source": "rollout_unmatched_start"},
                "external_threads": [],
            }

    class Origins:
        async def lookup_workflow_child_origins(
            self, pairs: tuple[tuple[str, str], ...]
        ) -> dict[tuple[str, str], tuple[str, str]]:
            candidates = {
                ("same-turn-thread", "same-turn"): ("same-workflow", "same-run"),
                ("different-turn-thread", "current-turn"): ("current-workflow", "current-run"),
                ("different-turn-thread", "last-turn"): ("last-workflow", "last-run"),
                ("missing-turn-thread", "missing-turn-last"): ("missing-workflow", "missing-run"),
            }
            return {pair: candidates[pair] for pair in pairs if pair in candidates}

    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: UnknownBridge(),
        runtime_lookup=lambda: SimpleNamespace(workflow_service=Origins()),
    )

    listed = await router.codex_threads()
    by_id = {row["id"]: row for row in listed["threads"]}
    assert by_id["same-turn-thread"]["task_kind"] == "workflow_child"
    assert by_id["same-turn-thread"]["current_execution"]["parent_run_id"] == "same-run"
    assert by_id["same-turn-thread"]["last_turn"]["parent_run_id"] == "same-run"
    assert "task_kind" not in by_id["different-turn-thread"]
    assert by_id["different-turn-thread"]["current_execution"]["parent_run_id"] == "current-run"
    assert by_id["different-turn-thread"]["last_turn"]["parent_run_id"] == "last-run"
    assert "task_kind" not in by_id["missing-turn-thread"]
    assert "task_kind" not in by_id["missing-turn-thread"]["current_execution"]
    assert by_id["missing-turn-thread"]["last_turn"]["parent_run_id"] == "missing-run"


@pytest.mark.asyncio
@pytest.mark.parametrize("response_mismatch", ["thread", "turn"])
async def test_exact_status_metadata_requires_matching_response_pair(
    response_mismatch: str,
) -> None:
    class MismatchedBridge(FakeBridge):
        async def status(
            self, thread_id: str, turn_id: str | None = None, activity_limit: int = 20
        ) -> dict[str, Any]:
            return {
                "thread_id": "other-thread" if response_mismatch == "thread" else thread_id,
                "turn_id": "other-turn" if response_mismatch == "turn" else turn_id,
                "state": "completed",
                "current_execution": {"turn_id": "requested-turn", "state": "completed"},
                "last_turn": {"turn_id": "requested-turn", "status": "completed"},
            }

    class Origins:
        async def lookup_workflow_child_origins(
            self, pairs: tuple[tuple[str, str], ...]
        ) -> dict[tuple[str, str], tuple[str, str]]:
            return {("status-thread", "requested-turn"): ("workflow", "run")}

    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: MismatchedBridge(),
        runtime_lookup=lambda: SimpleNamespace(workflow_service=Origins()),
    )

    status = await router.codex_status("status-thread", "requested-turn")
    assert "task_kind" not in status
    assert "parent_workflow_id" not in status


@pytest.mark.asyncio
@pytest.mark.parametrize("volatile_origin", [("other-workflow", "other-run"), None])
async def test_persisted_origin_does_not_override_volatile_ambiguity(
    volatile_origin: tuple[str, str] | None,
) -> None:
    class PersistedOrigins:
        async def lookup_workflow_child_origins(
            self, pairs: tuple[tuple[str, str], ...]
        ) -> dict[tuple[str, str], tuple[str, str]]:
            return {("child-thread", "child-turn"): ("workflow", "run")}

    router = ExecutionTargetRouter((LOCAL,), FakeBridge)
    key = ("child-thread", "child-turn")
    router._workflow_child_origins[key] = volatile_origin

    loaded = await router._load_persisted_workflow_child_origins([key], PersistedOrigins())

    assert loaded[key] is None
    assert router._workflow_child_origin(*key, loaded) is None


@pytest.mark.asyncio
async def test_old_child_last_turn_does_not_label_an_unknown_or_different_active_turn() -> None:
    class ChildBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            if kwargs.get("running_only"):
                rows = [
                    {
                        "id": "active-unknown",
                        "current_execution": {"state": "in_progress", "evidence": "live"},
                        "last_turn": {"turn_id": "old-child-turn", "status": "completed"},
                    },
                    {
                        "id": "active-ordinary",
                        "current_execution": {
                            "state": "running",
                            "turn_id": "ordinary-turn",
                            "evidence": "live",
                        },
                        "last_turn": {"turn_id": "old-child-turn", "status": "completed"},
                    },
                ]
            else:
                rows = [
                    {
                        "id": "active-unknown",
                        "current_execution": {
                            "state": "completed",
                            "turn_id": "old-child-turn",
                            "evidence": "persisted",
                        },
                        "last_turn": {"turn_id": "old-child-turn", "status": "completed"},
                    }
                ]
            return {"threads": rows, "next_cursor": None}

        async def status(
            self, thread_id: str, turn_id: str | None = None, activity_limit: int = 20
        ) -> dict[str, Any]:
            self.calls.append(("status", (thread_id, turn_id), {"activity_limit": activity_limit}))
            return {
                "thread_id": thread_id,
                "turn_id": turn_id,
                "state": "in_progress",
                "current_execution": {
                    "thread_id": thread_id,
                    "turn_id": "ordinary-turn",
                    "state": "in_progress",
                },
                "last_turn": {"turn_id": "old-child-turn", "status": "completed"},
            }

    class Workflows:
        async def list_running_workflows(self, *, limit: int) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    workflow_id="workflow-old",
                    run_id="run-old",
                    status="running",
                    created_at="2026-12-01T00:00:00.000Z",
                    updated_at="2026-12-18T00:00:00.000Z",
                    business_status=None,
                    jobs=(
                        SimpleNamespace(
                            job_id="job-old",
                            task_identity="nodes.agent",
                            state="SUCCEEDED",
                            thread_id="active-unknown",
                            turn_id="old-child-turn",
                        ),
                        SimpleNamespace(
                            job_id="job-old-ordinary",
                            task_identity="nodes.agent-ordinary",
                            state="SUCCEEDED",
                            thread_id="active-ordinary",
                            turn_id="old-child-turn",
                        ),
                    ),
                )
            ]

    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: ChildBridge(),
        runtime_lookup=lambda: SimpleNamespace(workflow_service=Workflows()),
    )

    result = await router.codex_threads(running_only=True)
    rows = {row["id"]: row for row in result["threads"]}

    assert "task_kind" not in rows["active-unknown"]
    assert rows["active-unknown"]["last_turn"]["task_kind"] == "workflow_child"
    assert "task_kind" not in rows["active-ordinary"]
    assert rows["active-ordinary"]["current_execution"]["turn_id"] == "ordinary-turn"
    assert rows["active-ordinary"]["last_turn"]["parent_run_id"] == "run-old"
    terminal = await router.codex_threads()
    assert terminal["threads"][0]["task_kind"] == "workflow_child"
    status = await router.codex_status("active-ordinary", "ordinary-turn")
    assert status["state"] == "in_progress"
    assert "task_kind" not in status["current_execution"]
    assert status["last_turn"]["parent_run_id"] == "run-old"


@pytest.mark.asyncio
async def test_running_child_metadata_batch_does_not_add_per_workflow_lookups() -> None:
    class ChildBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            rows = [
                {
                    "id": f"child-thread-{index}",
                    "current_execution": {
                        "state": "running",
                        "turn_id": f"child-turn-{index}",
                    },
                    "last_turn": {"turn_id": f"child-turn-{index}"},
                }
                for index in range(100)
            ]
            return {"threads": rows, "next_cursor": None}

    class Workflows:
        def __init__(self) -> None:
            self.list_calls: list[int] = []

        async def list_running_workflows(self, *, limit: int) -> list[SimpleNamespace]:
            self.list_calls.append(limit)
            return [
                SimpleNamespace(
                    workflow_id=f"workflow-{index}",
                    run_id=f"run-{index}",
                    status="running",
                    created_at="2026-12-01T00:00:00.000Z",
                    updated_at="2026-12-18T00:00:00.000Z",
                    business_status=None,
                    jobs=(
                        SimpleNamespace(
                            job_id=f"job-{index}",
                            task_identity="nodes.agent",
                            state="RUNNING",
                            thread_id=f"child-thread-{index}",
                            turn_id=f"child-turn-{index}",
                        ),
                    ),
                )
                for index in range(100)
            ]

    workflows = Workflows()
    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: ChildBridge(),
        runtime_lookup=lambda: SimpleNamespace(workflow_service=workflows),
    )

    result = await router.codex_threads(running_only=True)
    children = [row for row in result["threads"] if row.get("task_kind") == "workflow_child"]

    assert len(children) == 100
    assert workflows.list_calls == [101]


def test_workflow_child_origin_index_is_bounded_and_conflicts_invalidate() -> None:
    class CachedWorkflowChildren:
        def __init__(self) -> None:
            self.available = True

        def cached_workflow_child_turns(self) -> tuple[tuple[str, ...], ...]:
            if not self.available:
                return ()
            rows: list[tuple[str, ...]] = [
                (
                    "same-thread",
                    "same-turn",
                    "workflow",
                    "run",
                    "codex_job",
                    "job-one",
                ),
                (
                    "same-thread",
                    "same-turn",
                    "workflow",
                    "run",
                    "agent_invocation",
                    "invocation-two",
                ),
                (
                    "other-thread",
                    "same-turn",
                    "different-workflow",
                    "different-run",
                    "agent_invocation",
                    "invocation-three",
                ),
                (
                    "other-thread",
                    "same-turn",
                    "another-workflow",
                    "another-run",
                    "codex_job",
                    "job-four",
                ),
            ]
            rows.extend(
                (
                    f"thread-{index}",
                    f"turn-{index}",
                    "workflow",
                    "run",
                    "codex_job",
                    f"job-{index}",
                )
                for index in range(_MAX_WORKFLOW_CHILD_ORIGINS - 1)
            )
            return tuple(rows)

    service = CachedWorkflowChildren()
    router = ExecutionTargetRouter(
        (LOCAL,),
        FakeBridge,
        runtime_lookup=lambda: SimpleNamespace(workflow_service=service),
    )

    router._refresh_cached_workflow_child_origins()

    assert len(router._workflow_child_origins) == _MAX_WORKFLOW_CHILD_ORIGINS
    assert router._workflow_child_origin("thread-0", "turn-0") == ("workflow", "run")
    assert (
        router._workflow_child_origin(
            f"thread-{_MAX_WORKFLOW_CHILD_ORIGINS - 2}",
            f"turn-{_MAX_WORKFLOW_CHILD_ORIGINS - 2}",
        )
        is None
    )
    assert router._workflow_child_origin("same-thread", "same-turn") == ("workflow", "run")
    assert router._workflow_child_origin("other-thread", "same-turn") is None
    service.available = False
    router._refresh_cached_workflow_child_origins()
    assert router._workflow_child_origin("same-thread", "same-turn") == ("workflow", "run")


@pytest.mark.asyncio
async def test_workflow_child_metadata_is_omitted_for_ambiguous_or_missing_identity() -> None:
    class NativeBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            rows = [
                {"id": "ambiguous-thread", "last_turn": {"turn_id": "same-turn"}},
                {"id": "missing-thread", "last_turn": {"turn_id": "missing-turn"}},
            ]
            return {"threads": rows, "next_cursor": None}

    class Workflows:
        async def list_running_workflows(self, *, limit: int) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    workflow_id=workflow_id,
                    run_id=run_id,
                    status="running",
                    created_at="2026-12-01T00:00:00.000Z",
                    updated_at="2026-12-17T00:00:00.000Z",
                    business_status=None,
                    jobs=jobs,
                )
                for workflow_id, run_id, jobs in (
                    (
                        "workflow-a",
                        "run-a",
                        (
                            SimpleNamespace(
                                job_id="job-a",
                                task_identity="nodes.agent",
                                state="RUNNING",
                                thread_id="ambiguous-thread",
                                turn_id="same-turn",
                            ),
                        ),
                    ),
                    (
                        "workflow-b",
                        "run-b",
                        (
                            SimpleNamespace(
                                job_id="job-b",
                                task_identity="nodes.agent",
                                state="RUNNING",
                                thread_id="ambiguous-thread",
                                turn_id="same-turn",
                            ),
                        ),
                    ),
                    (
                        "workflow-c",
                        "run-c",
                        (
                            SimpleNamespace(
                                job_id="job-c",
                                task_identity="nodes.agent",
                                state="RUNNING",
                                thread_id="missing-thread",
                                turn_id=None,
                            ),
                        ),
                    ),
                )
            ]

    router = ExecutionTargetRouter(
        (LOCAL,),
        lambda: NativeBridge(),
        runtime_lookup=lambda: SimpleNamespace(workflow_service=Workflows()),
    )

    result = await router.codex_threads(running_only=True)

    ambiguous = next(row for row in result["threads"] if row["id"] == "ambiguous-thread")
    missing = next(row for row in result["threads"] if row["id"] == "missing-thread")
    assert "task_kind" not in ambiguous
    assert "parent_workflow_id" not in ambiguous
    assert "task_kind" not in missing


@pytest.mark.asyncio
async def test_persistent_child_index_restores_terminal_list_running_status_and_wait(
    tmp_path: Any,
) -> None:
    state_root = tmp_path / "workflow-state"
    candidates = (
        (
            "durable-child",
            "finished-turn",
            "workflow-parent",
            "run-parent",
            "codex_job",
            "job-terminal",
        ),
        (
            "reused-thread",
            "old-child-turn",
            "workflow-parent",
            "run-parent",
            "agent_invocation",
            "invocation-old",
        ),
    )
    await asyncio.to_thread(record_workflow_child_origins, state_root, candidates)
    service = WorkflowService(
        SimpleNamespace(state_root=state_root, allowed_roots=()),
        codex_bridge_port=18001,
    )

    class PersistentBridge(FakeBridge):
        async def threads(self, thread_id=None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("threads", (thread_id,), kwargs))
            rows = [
                {
                    "id": "durable-child",
                    "current_execution": {"state": "completed", "turn_id": "finished-turn"},
                    "last_turn": {"turn_id": "finished-turn", "status": "completed"},
                },
                {
                    "id": "reused-thread",
                    "current_execution": {"state": "running"},
                    "last_turn": {"turn_id": "old-child-turn", "status": "completed"},
                },
                {"id": "ordinary-thread", "last_turn": {"turn_id": "ordinary-turn"}},
            ]
            if thread_id is not None:
                return {"thread": next(row for row in rows if row["id"] == thread_id)}
            return {"threads": rows, "next_cursor": None}

        async def status(
            self, thread_id: str, turn_id: str | None = None, activity_limit: int = 20
        ) -> dict[str, Any]:
            self.calls.append(("status", (thread_id, turn_id), {"activity_limit": activity_limit}))
            if thread_id == "reused-thread":
                return {
                    "thread_id": thread_id,
                    "state": "running",
                    "current_execution": {"state": "running"},
                    "last_turn": {"turn_id": "old-child-turn", "status": "completed"},
                }
            return {
                "thread_id": thread_id,
                "turn_id": turn_id,
                "state": "completed",
                "current_execution": {"state": "completed", "turn_id": turn_id},
                "last_turn": {"turn_id": turn_id, "status": "completed"},
            }

        async def wait(self, thread_id: str, turn_id: str, timeout_seconds=None) -> dict[str, Any]:
            return {
                "thread_id": thread_id,
                "turn_id": turn_id,
                "state": "completed",
                "latest_agent_message": "finished",
            }

    class NativeTasks:
        async def list_running(self, *, limit: int) -> list[dict[str, Any]]:
            return [
                {
                    "id": "native-task",
                    "task_kind": "native_task",
                    "last_turn": {"turn_id": "finished-turn"},
                }
            ]

    async def no_running_workflows(*, limit: int) -> list[Any]:
        return []

    service.list_running_workflows = no_running_workflows  # type: ignore[attr-defined]
    lookup_calls = 0
    original_lookup = service.lookup_workflow_child_origins

    async def tracked_lookup(pairs: Any) -> Any:
        nonlocal lookup_calls
        lookup_calls += 1
        return await original_lookup(pairs)

    service.lookup_workflow_child_origins = tracked_lookup  # type: ignore[method-assign]
    runtime = SimpleNamespace(native_task_registry=NativeTasks(), workflow_service=service)
    bridge = PersistentBridge()
    router = ExecutionTargetRouter((LOCAL,), lambda: bridge, runtime_lookup=lambda: runtime)
    router._workflow_child_origins.update(
        {
            (f"cached-thread-{index}", f"cached-turn-{index}"): ("cached-workflow", "cached-run")
            for index in range(_MAX_WORKFLOW_CHILD_ORIGINS)
        }
    )

    normal = await router.codex_threads()
    rows = {row["id"]: row for row in normal["threads"]}
    assert rows["durable-child"]["task_kind"] == "workflow_child"
    assert rows["durable-child"]["parent_workflow_id"] == "workflow-parent"
    assert rows["durable-child"]["last_turn"]["parent_run_id"] == "run-parent"
    assert "task_kind" not in rows["reused-thread"]
    assert rows["reused-thread"]["last_turn"]["task_kind"] == "workflow_child"
    assert "task_kind" not in rows["ordinary-thread"]

    running = await router.codex_threads(running_only=True)
    running_rows = {row["id"]: row for row in running["threads"]}
    assert running_rows["durable-child"]["task_kind"] == "workflow_child"
    assert running_rows["native-task"]["task_kind"] == "native_task"
    assert "task_kind" not in running_rows["reused-thread"]

    status = await router.codex_status("durable-child", "finished-turn")
    assert status["current_execution"]["task_kind"] == "workflow_child"
    assert status["last_turn"]["parent_workflow_id"] == "workflow-parent"
    reused_status = await router.codex_status("reused-thread")
    assert "task_kind" not in reused_status
    assert reused_status["last_turn"]["parent_run_id"] == "run-parent"

    waited = await router.codex_wait("durable-child", "finished-turn", timeout_seconds=0)
    assert waited["task_kind"] == "workflow_child"
    assert waited["parent_run_id"] == "run-parent"
    assert "current_execution" not in waited
    assert "last_turn" not in waited

    remote = FakeRemote({"threads": [], "next_cursor": None})
    remote_router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK),
        lambda: bridge,
        remote_clients={"notebook": remote},
        runtime_lookup=lambda: runtime,
    )
    lookups_before_remote = lookup_calls
    await remote_router.codex_threads(target_id="notebook")
    assert remote.calls[0][0] == "codex_threads"
    assert lookup_calls == lookups_before_remote
    assert len(router._workflow_child_origins) == _MAX_WORKFLOW_CHILD_ORIGINS


@pytest.mark.asyncio
async def test_unsupported_remote_running_only_returns_safe_upstream_error() -> None:
    class OldRemote(FakeRemote):
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((name, arguments))
            if arguments.get("running_only") is True:
                raise ExecutionTargetError("execution target returned an upstream tool error")
            return {"threads": [], "next_cursor": None}

    remote = OldRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    await router.codex_threads(target_id="notebook")
    with pytest.raises(ExecutionTargetError, match="upstream tool error"):
        await router.codex_threads(target_id="notebook", running_only=True)

    assert len(remote.calls) == 2
    assert "target_id" not in remote.calls[1][1]


@pytest.mark.parametrize("native_id", [1, "1"])
def test_request_handles_preserve_original_request_id_type_and_scope(native_id: int | str) -> None:
    handle = _request_handle("notebook", native_id)

    assert handle.startswith("notebook::request::")
    assert _parse_request_handle(handle) == ("notebook", native_id)
    assert _request_handle("other", native_id) != handle


@pytest.mark.parametrize(
    "payload",
    [
        "e30",  # Empty object has no original request ID.
        "eyJyZXF1ZXN0X2lkIjp0cnVlfQ",  # Boolean is not a valid integer request ID.
        "eyJyZXF1ZXN0X2lkIjoxLCJleHRyYSI6Mn0",  # Payload contains more than the original ID.
    ],
)
def test_malformed_request_handle_payload_is_rejected(payload: str) -> None:
    with pytest.raises(ExecutionTargetError, match="malformed"):
        _parse_request_handle(f"notebook::request::{payload}")


@pytest.mark.asyncio
async def test_remote_pending_request_uses_target_handle_and_is_rewritten() -> None:
    remote = FakeRemote(
        {
            "thread_id": "native-remote",
            "pending_request": {"thread_id": "native-remote", "request_id": 1},
            "latest_activity": {"thread_id": "native-remote"},
            "recent_activities": [{"thread_id": "native-remote"}],
        }
    )
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    result = await router.codex_status("notebook::native-remote")

    handle = result["pending_request"]["request_id"]
    assert _parse_request_handle(handle) == ("notebook", 1)
    assert result["thread_id"] == "notebook::native-remote"
    assert result["pending_request"]["thread_id"] == "notebook::native-remote"
    assert result["latest_activity"]["thread_id"] == "notebook::native-remote"
    assert result["recent_activities"][0]["thread_id"] == "notebook::native-remote"


@pytest.mark.asyncio
async def test_approval_and_user_input_decode_target_request_handles() -> None:
    remote = FakeRemote({"thread_id": "native-remote"})
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK), lambda: FakeBridge(), remote_clients={"notebook": remote}
    )

    await router.codex_approval(_request_handle("notebook", 1), "accept")
    await router.codex_user_input(_request_handle("notebook", "1"), {"q": ["answer"]})

    assert remote.calls == [
        ("codex_approval", {"request_id": 1, "decision": "accept"}),
        ("codex_user_input", {"request_id": "1", "answers": {"q": ["answer"]}}),
    ]


@pytest.mark.asyncio
async def test_virtual_thread_ids_are_not_sent_as_approval_or_input_request_ids() -> None:
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK)
    native_id = "codexbridge-native-task:v1:" + "a" * 32
    workflow_id = "codexbridge-workflow-run:v1:workflow-id"

    with pytest.raises(ExecutionTargetError, match="virtual threads"):
        await router.codex_approval(native_id, "accept")
    with pytest.raises(ExecutionTargetError, match="virtual threads"):
        await router.codex_user_input(workflow_id, {"question": ["answer"]})

    assert bridge.calls == []
    assert all(not client.calls for client in remotes.values())


@pytest.mark.asyncio
async def test_local_pending_approval_id_takes_precedence_over_remote_handle() -> None:
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK)
    collision_id = _request_handle("notebook", 1)
    bridge.pending_requests.add(collision_id)

    await router.codex_approval(collision_id, "accept")

    assert bridge.calls == [("approve", (collision_id, "accept"), {})]
    assert remotes["notebook"].calls == []


@pytest.mark.asyncio
async def test_local_pending_user_input_id_takes_precedence_over_remote_handle() -> None:
    router, bridge, remotes = make_router(LOCAL, NOTEBOOK)
    collision_id = _request_handle("notebook", 1)
    bridge.pending_requests.add(collision_id)

    await router.codex_user_input(collision_id, {"q": ["answer"]})

    assert bridge.calls == [("answer", (collision_id, {"q": ["answer"]}), {})]
    assert remotes["notebook"].calls == []


@pytest.mark.parametrize(
    "handle", ["bad::request::e30", "unknown::request::e30", "notebook::request::@@"]
)
@pytest.mark.asyncio
async def test_malformed_or_unknown_request_handles_are_rejected(handle: str) -> None:
    router, _, _ = make_router(LOCAL, NOTEBOOK)

    with pytest.raises(ExecutionTargetError):
        await router.codex_approval(handle, "accept")


@pytest.mark.asyncio
async def test_raw_local_request_id_remains_unchanged() -> None:
    router, bridge, _ = make_router(LOCAL)

    await router.codex_approval("local::native-request", "accept")

    assert bridge.calls[0][0:2] == ("approve", ("local::native-request", "accept"))


@pytest.mark.asyncio
async def test_remote_target_availability_is_independent() -> None:
    offline = FakeRemote()
    offline.available = False
    online = FakeRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK, OTHER),
        lambda: FakeBridge(),
        remote_clients={"notebook": offline, "other": online},
    )

    result = await router.target_list()

    assert result["selection_required"] is True
    assert result["targets"] == [
        {"id": "main-pc", "name": "Main PC", "kind": "local", "available": True},
        {
            "id": "notebook",
            "name": "Notebook PC",
            "kind": "remote",
            "available": False,
        },
        {"id": "other", "name": "Other PC", "kind": "remote", "available": True},
    ]
    assert all("url" not in target for target in result["targets"])


class ConcurrentSession:
    def __init__(self) -> None:
        self.entered = 0
        self.one_entered = asyncio.Event()
        self.both_entered = asyncio.Event()
        self.release = asyncio.Event()

    async def call_tool(self, _name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        self.entered += 1
        self.one_entered.set()
        if self.entered == 2:
            self.both_entered.set()
        await self.release.wait()
        from mcp import types

        return types.CallToolResult(content=[], structuredContent={"ok": True})


@pytest.mark.asyncio
async def test_remote_tool_calls_on_one_target_are_not_serialized() -> None:
    client = ExecutionTargetClient(NOTEBOOK)
    client._connected = True
    session = ConcurrentSession()
    client._session = session

    calls = [
        asyncio.create_task(client.call_tool("codex_status", {"thread_id": str(index)}))
        for index in range(2)
    ]
    await asyncio.wait_for(session.both_entered.wait(), timeout=1)
    session.release.set()
    await asyncio.gather(*calls)


@pytest.mark.asyncio
async def test_remote_tool_calls_on_different_targets_are_not_serialized() -> None:
    first_client = ExecutionTargetClient(NOTEBOOK)
    second_client = ExecutionTargetClient(OTHER)
    first_client._connected = True
    second_client._connected = True
    first_session = ConcurrentSession()
    second_session = ConcurrentSession()
    first_client._session = first_session
    second_client._session = second_session

    calls = [
        asyncio.create_task(first_client.call_tool("codex_status", {"thread_id": "one"})),
        asyncio.create_task(second_client.call_tool("codex_status", {"thread_id": "two"})),
    ]
    await asyncio.wait_for(
        asyncio.gather(first_session.one_entered.wait(), second_session.one_entered.wait()),
        timeout=1,
    )
    first_session.release.set()
    second_session.release.set()
    await asyncio.gather(*calls)


class ToolListSession:
    def __init__(self, tools: set[str], targets: dict[str, Any]) -> None:
        self.tools = tools
        self.targets = targets

    async def list_tools(self, *, params=None):
        return types.ListToolsResult(
            tools=[types.Tool(name=name, inputSchema={"type": "object"}) for name in self.tools]
        )

    async def call_tool(self, _name: str, _arguments: dict[str, Any]) -> types.CallToolResult:
        return types.CallToolResult(content=[], structured_content=self.targets)


@pytest.mark.asyncio
async def test_remote_compatibility_requires_all_tools_and_a_leaf_gateway() -> None:
    compatible = ExecutionTargetClient(NOTEBOOK)
    compatible._session = ToolListSession(
        set(_REQUIRED_TARGET_TOOLS),
        {"targets": [{"id": "local"}], "selection_required": False},
    )
    await compatible._validate_leaf()
    assert not _REQUIRED_TARGET_TOOLS.intersection(
        {"codex_setup", "codex_setup_capabilities", "codex_setup_confirm"}
    )

    missing = ExecutionTargetClient(NOTEBOOK)
    missing._session = ToolListSession(
        set(_REQUIRED_TARGET_TOOLS) - {"codex_steer"},
        {"targets": [{"id": "local"}], "selection_required": False},
    )
    with pytest.raises(ExecutionTargetError, match="protocol-incompatible"):
        await missing._validate_leaf()

    nested = ExecutionTargetClient(NOTEBOOK)
    nested._session = ToolListSession(
        set(_REQUIRED_TARGET_TOOLS),
        {"targets": [{"id": "local"}, {"id": "other"}], "selection_required": True},
    )
    with pytest.raises(ExecutionTargetError, match="single-target leaf"):
        await nested._validate_leaf()


@pytest.mark.asyncio
async def test_remote_final_answer_support_is_explicit_and_does_not_change_leaf_requirement() -> (
    None
):
    supported = ExecutionTargetClient(NOTEBOOK)
    supported._session = ToolListSession(
        set(_REQUIRED_TARGET_TOOLS) | {"codex_final_answer"},
        {"targets": [{"id": "leaf-main"}], "selection_required": False},
    )
    await supported._validate_leaf()

    legacy = ExecutionTargetClient(NOTEBOOK)
    legacy._session = ToolListSession(
        set(_REQUIRED_TARGET_TOOLS),
        {"targets": [{"id": "leaf-main"}], "selection_required": False},
    )
    await legacy._validate_leaf()

    assert supported.supports_tool("codex_final_answer")
    assert supported.leaf_target_id == "leaf-main"
    assert not legacy.supports_tool("codex_final_answer")
    assert legacy.connected is False


@pytest.mark.asyncio
async def test_remote_client_rechecks_optional_tool_support_before_calling() -> None:
    class NoCallSession:
        calls: list[str] = []

        async def call_tool(self, name: str, _arguments: dict[str, Any]) -> None:
            self.calls.append(name)

    client = ExecutionTargetClient(NOTEBOOK)
    client._connected = True
    session = NoCallSession()
    client._session = session

    with pytest.raises(ExecutionTargetError, match="does not support final-answer"):
        await client.call_tool("codex_final_answer", {"thread_id": "t", "turn_id": "u"})

    assert session.calls == []


def test_remote_result_extraction_prefers_structured_content() -> None:
    result = types.CallToolResult(
        content=[types.TextContent(type="text", text='{"source":"text"}')],
        structured_content={"source": "structured"},
    )

    assert _extract_dict_result(result) == {"source": "structured"}


def test_remote_result_extraction_accepts_one_json_text_content() -> None:
    result = types.CallToolResult(content=[types.TextContent(type="text", text='{"ok":true}')])

    assert _extract_dict_result(result) == {"ok": True}


def test_remote_input_required_and_error_results_are_not_success() -> None:
    with pytest.raises(ExecutionTargetError, match="input-required"):
        _extract_dict_result(types.InputRequiredResult(inputRequests={}, requestState="state"))

    with pytest.raises(ExecutionTargetError, match="upstream tool error"):
        _extract_dict_result(
            types.CallToolResult(
                content=[types.TextContent(type="text", text="unsafe detail")],
                isError=True,
            )
        )


class RaisingSession:
    def __init__(self) -> None:
        self.calls = 0

    async def call_tool(self, _name: str, _arguments: dict[str, Any]) -> None:
        self.calls += 1
        raise TimeoutError("private url and prompt must not leak")


@pytest.mark.asyncio
async def test_remote_write_timeout_is_not_retried_or_echoed() -> None:
    client = ExecutionTargetClient(NOTEBOOK)
    client._connected = True
    session = RaisingSession()
    client._session = session

    with pytest.raises(
        ExecutionTargetError, match="outcome unknown; request was not retried"
    ) as exc:
        await client.call_tool("codex_start", {"cwd": "private", "prompt": "private"})

    assert session.calls == 1
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
async def test_remote_startup_failure_is_isolated_from_other_targets() -> None:
    offline = FakeRemote()
    offline.error = ExecutionTargetError("private endpoint URL")
    online = FakeRemote()
    router = ExecutionTargetRouter(
        (LOCAL, NOTEBOOK, OTHER),
        lambda: FakeBridge(),
        remote_clients={"notebook": offline, "other": online},
    )

    await router.start()
    result = await router.target_list()

    assert [item["available"] for item in result["targets"]] == [True, False, True]
    assert "private endpoint URL" not in str(result)
