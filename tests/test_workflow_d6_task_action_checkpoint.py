from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from codex_bridge.workflows import d6_variable_runtime, strict_executor


def test_d6_d5_checkpoint_provider_accepts_extended_task_action_without_changing_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class Adapter:
        _scope_plan = SimpleNamespace(is_d5_revision=True)

        def configure_d5_checkpoint_provider(self, provider: Any) -> None:
            captured["provider"] = provider

    identity = {"run_id": "run-test"}
    monkeypatch.setattr(strict_executor, "_d5_plan_sha256", lambda _adapter: "plan-test")

    def run_checkpoint(
        _root: str,
        _run_id: str,
        _roots: list[str],
        _identity: dict[str, Any],
        _plan_sha256: str,
        action: str,
        payload: dict[str, Any],
        *,
        checkpoint_runner: Any,
    ) -> tuple[str, dict[str, Any]]:
        assert checkpoint_runner is not None
        return action, payload

    monkeypatch.setattr(strict_executor, "_run_d5_checkpoint_step", run_checkpoint)
    d6_variable_runtime._configure_d6_d5_checkpoint_provider(
        Adapter(),
        "{}",
        {
            "checkpoint_identity": identity,
            "d5_plan_sha256": "plan-test",
            "root_directory": "unused-test-root",
        },
        agent_action_handler=None,
    )

    result = captured["provider"](
        "task_action",
        "do[0].route_branch",
        "route_branch",
        "switch",
        {"switch": [{"select_nonempty": {"when": "${ true }", "then": "accepted"}}]},
        {"items": ["one"]},
        {},
        "/do/0/route_branch",
        [],
        "do",
        1,
    )

    assert result == (
        "task_action",
        {
            "task_identity": "do[0].route_branch",
            "task_name": "route_branch",
            "operation": "switch",
            "task_spec": {
                "switch": [{"select_nonempty": {"when": "${ true }", "then": "accepted"}}]
            },
            "input": {"items": ["one"]},
            "variables": {},
            "node_id": "/do/0/route_branch",
            "iteration_vector": [],
        },
    )

    with pytest.raises(d6_variable_runtime.D6VariableRuntimeError):
        captured["provider"](
            "task_action",
            "do[0].route_branch",
            "route_branch",
            "switch",
            {"switch": []},
            {},
            {},
            "/do/0/route_branch",
            [],
            "other",
            1,
        )
    with pytest.raises(d6_variable_runtime.D6VariableRuntimeError):
        captured["provider"](
            "task_action",
            "do[0].route_branch",
            "route_branch",
            "switch",
            {"switch": []},
            {},
            {},
            "/do/0/route_branch",
            [],
            "do",
            True,
        )
