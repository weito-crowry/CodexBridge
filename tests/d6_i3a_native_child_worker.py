from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from dbos import DBOS, SetWorkflowID

from codex_bridge.workflows import d6_child_preparation, d6_native_executor, d6_variable_runtime
from codex_bridge.workflows.d6_child_preparation import D6ChildWorkflowPreparer
from codex_bridge.workflows.d6_native_executor import (
    execute_d6_native_child_workflow,
    execute_d6_native_root_workflow,
)
from codex_bridge.workflows.worker import _dbos_config


def _install_fake_agent_provider(
    state_path: str,
    authority_json: str,
    *,
    uncertain: bool = False,
    crash_after_dispatch_receipt: bool = False,
    block_preflight_directory: str | None = None,
    block_observation_directory: str | None = None,
    recipe_response_mode: str | None = None,
) -> None:
    from codex_bridge.workflows import d6_agent_runtime, strict_executor
    from codex_bridge.workflows.agent_contracts import (
        AgentRequest,
        DispatchReceipt,
        Observation,
        OptionCapability,
        PreparedProviderRequest,
        ProviderCapabilities,
        ProviderRegistry,
        TargetContext,
    )

    authority = json.loads(authority_json)
    context = TargetContext(
        "codex",
        "default",
        1,
        f"http://127.0.0.1:{authority['port']}",
        authority["workspace_root"],
    )

    class FakeAgentProvider:
        def __init__(self) -> None:
            self.structured_responses: dict[str, str | None] = {}

        def _recipe_response(
            self,
            dispatch_index: int,
            prompt: str | None = None,
        ) -> dict[str, Any]:
            if recipe_response_mode is None:
                raise ValueError("structured recipe response mode is not enabled")
            if recipe_response_mode.startswith("d7-i2"):
                if prompt is None:
                    raise ValueError("D7-I2 fake response requires its rendered prompt")
                role_match = re.search(
                    r"^Operation: (repair|verification|review)$", prompt, re.MULTILINE
                )
                issue_match = re.search(r"^Issue ID: ([a-z0-9-]+)$", prompt, re.MULTILINE)
                attempt_match = re.search(r"^Attempt number: ([0-9]+)$", prompt, re.MULTILINE)
                if role_match is None or issue_match is None or attempt_match is None:
                    raise ValueError("D7-I2 fake prompt is missing operation identity")
                role = role_match.group(1)
                issue_id = issue_match.group(1)
                attempt = int(attempt_match.group(1))
                if role == "repair":
                    return {
                        "version": 1,
                        "summary": "Synthetic fake-provider repair report; no source was changed.",
                        "changed_files": [],
                        "test_files_changed": False,
                    }
                if role == "verification":
                    command_match = re.search(r"^Exact command: (.+)$", prompt, re.MULTILINE)
                    command_id_match = re.search(r"^Command ID: (.+)$", prompt, re.MULTILINE)
                    if command_match is None or command_id_match is None:
                        raise ValueError("D7-I2 fake verification prompt lacks command identity")
                    is_unknown = recipe_response_mode.endswith("unknown") and issue_id == "issue-a"
                    return {
                        "version": 1,
                        "executed": not is_unknown,
                        "command_id": command_id_match.group(1),
                        "command": command_match.group(1),
                        "exit_code": None
                        if is_unknown
                        else int(issue_id == "issue-a" and attempt == 1),
                        "summary": (
                            "Synthetic fake-provider verification report; command was not run."
                        ),
                        "evidence_ref": f"fake-provider:verification:{issue_id}:{attempt}",
                        "unverifiable_reason": "synthetic uncertainty" if is_unknown else None,
                    }
                is_unknown = recipe_response_mode.endswith("unknown") and issue_id == "issue-a"
                return {
                    "version": 1,
                    "verdict": "UNKNOWN" if is_unknown else "OK",
                    "reason": "Synthetic fake-provider review report; no Git diff was inspected.",
                    "findings": (
                        [
                            {
                                "code": "FAKE_REVIEW_UNCERTAIN",
                                "message": "The fake provider marks this review uncertain.",
                                "evidence_ref": f"fake-provider:review:{issue_id}:{attempt}",
                            }
                        ]
                        if is_unknown
                        else []
                    ),
                }
            repair_passed = dispatch_index == 2 and recipe_response_mode != "review-skip"
            if dispatch_index <= 2:
                return {
                    "version": 1,
                    "tests_passed": repair_passed,
                    "summary": "Fake structured repair result",
                    "changed_files": ["src/bounds.py"],
                }
            if recipe_response_mode == "review-invalid":
                return {
                    "version": 1,
                    "verdict": "OK",
                    "reason": "The repaired fixture meets the acceptance criteria.",
                    "findings": [
                        {
                            "check": "independent tests",
                            "result": "all tests passed",
                            "evidence": 5,
                        }
                    ],
                }
            return {
                "version": 1,
                "verdict": "OK",
                "reason": "The repaired fixture meets the acceptance criteria.",
                "findings": [
                    {
                        "check": "independent tests",
                        "result": "all tests passed",
                        "evidence": "5 tests passed; test hash unchanged",
                    }
                ],
            }

        def capabilities(self, target: str) -> ProviderCapabilities:
            if target != "default":
                raise ValueError("unsupported test target")
            return ProviderCapabilities(
                provider="codex",
                target="default",
                operations=("invoke", "observe", "wait", "interrupt"),
                session_modes=("new", "continue"),
                option_rules=(
                    (
                        OptionCapability("model", ("new", "continue"), ("string",)),
                        OptionCapability("reasoning_effort", ("new", "continue"), ("string",)),
                    )
                    if recipe_response_mode is not None
                    else ()
                ),
                endpoint=context.endpoint,
                workspace=context.workspace,
            )

        def prepare(
            self,
            request: AgentRequest,
            target_context: TargetContext,
        ) -> PreparedProviderRequest:
            if target_context != context:
                raise ValueError("wrong fake target context")
            return PreparedProviderRequest(request, target_context)

        def preflight(self, request: Any) -> None:
            del request
            if block_preflight_directory is None:
                return
            gate = Path(block_preflight_directory)
            gate.mkdir(parents=True, exist_ok=True)
            (gate / "preflight-entered").write_text("entered", encoding="ascii")
            deadline = time.monotonic() + 60
            while not (gate / "release-preflight").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("fake preflight release marker was not written")
                time.sleep(0.01)

        def dispatch(
            self,
            prepared: PreparedProviderRequest,
            client_request_id: str,
        ) -> DispatchReceipt:
            stable_id = client_request_id[-32:]
            handle = {
                "thread_id": f"thread-{stable_id}",
                "turn_id": f"turn-{stable_id}",
            }
            with sqlite3.connect(state_path) as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS dispatch_attempts "
                    "(attempt_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "client_request_id TEXT NOT NULL)"
                )
                dispatch_index = (
                    connection.execute("SELECT count(*) FROM dispatch_attempts").fetchone()[0] + 1
                )
                connection.execute(
                    "INSERT INTO dispatch_attempts (client_request_id) VALUES (?)",
                    (client_request_id,),
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS dispatches "
                    "(client_request_id TEXT PRIMARY KEY, handle_json TEXT NOT NULL, "
                    "prompt TEXT NOT NULL)"
                )
                connection.execute(
                    "INSERT OR IGNORE INTO dispatches VALUES (?, ?, ?)",
                    (
                        client_request_id,
                        json.dumps(handle, sort_keys=True),
                        prepared.prompt
                        if recipe_response_mode is not None
                        and recipe_response_mode.startswith("d7-i2")
                        else "[structured-recipe-test]"
                        if recipe_response_mode is not None
                        else prepared.prompt,
                    ),
                )
            if recipe_response_mode is not None:
                self.structured_responses[handle["thread_id"]] = json.dumps(
                    self._recipe_response(dispatch_index, prepared.prompt),
                    separators=(",", ":"),
                )
            if uncertain:
                return DispatchReceipt.uncertain()
            return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

        def observe(self, handle: object, target_context: TargetContext) -> Observation:
            if target_context != context or type(handle) is not dict:
                raise ValueError("wrong fake observation context")
            if block_observation_directory is not None:
                gate = Path(block_observation_directory)
                gate.mkdir(parents=True, exist_ok=True)
                (gate / "observation-entered").write_text("entered", encoding="ascii")
                deadline = time.monotonic() + 60
                while not (gate / "release-observation").exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("fake observation release marker was not written")
                    time.sleep(0.01)
            with sqlite3.connect(state_path) as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS observations "
                    "(thread_id TEXT PRIMARY KEY, count INTEGER NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO observations VALUES (?, 1) ON CONFLICT(thread_id) "
                    "DO UPDATE SET count=count+1",
                    (handle["thread_id"],),
                )
            return Observation(
                "COMPLETED",
                handle=handle,
                remote_state="completed",
                final_text=self.structured_responses.get(handle["thread_id"], "fake-complete"),
            )

        def interrupt(
            self,
            handle: object,
            target_context: TargetContext,
            client_request_id: str,
        ) -> DispatchReceipt:
            if target_context != context:
                raise ValueError("wrong fake interrupt context")
            return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

    provider = FakeAgentProvider()
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})
    d6_agent_runtime._build_d6_agent_runtime = lambda _port, _roots, _workspace: (
        provider,
        registry,
        context,
    )
    if crash_after_dispatch_receipt:
        executor_type = strict_executor.AgentInvocationExecutor

        class CrashAfterDispatchReceipt(executor_type):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                def inject(point: str) -> None:
                    if point == "after_receipt_before_dispatch_checkpoint":
                        os._exit(86)

                kwargs["fault_injector"] = inject
                super().__init__(*args, **kwargs)

        strict_executor.AgentInvocationExecutor = CrashAfterDispatchReceipt


def _install_fault_injection(
    mode: str,
    marker_path: str,
    *,
    bootstrap: dict[str, Any],
    root_directory: Path,
) -> None:
    if mode not in {
        "start-crash",
        "start-crash-prepared",
        "recover-count-prepared",
        "start-crash-mutation",
        "start-crash-receipt",
        "start-crash-after-receipt",
        "start-git-checkpoint-crash",
        "start-git-commit-crash-after-apply",
        "start-git-stage-crash-after-apply",
        "start-git-push-crash-after-apply",
    }:
        if (
            not isinstance(bootstrap.get("git_observation_test"), dict)
            and not isinstance(bootstrap.get("git_commit_test"), dict)
            and not isinstance(bootstrap.get("git_stage_test"), dict)
            and not isinstance(bootstrap.get("git_push_test"), dict)
        ):
            return
    marker = Path(marker_path)

    if mode in {"start-crash", "start-crash-prepared", "recover-count-prepared"}:
        count_path = marker.with_name("child-input-evaluation-count.txt")
        original_evaluate = d6_child_preparation._evaluate_child_input

        def count_evaluations(*args: Any, **kwargs: Any) -> Any:
            count = int(count_path.read_text(encoding="ascii")) if count_path.exists() else 0
            count += 1
            count_path.write_text(str(count), encoding="ascii")
            result = original_evaluate(*args, **kwargs)
            if mode in {"start-crash-prepared", "recover-count-prepared"}:
                return {"item": f"prepared-{count}"}
            return result

        d6_child_preparation._evaluate_child_input = count_evaluations

    if mode == "start-crash":
        original_body = d6_native_executor._execute_d6_native_root_body

        def crash_after_root_result(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = original_body(*args, **kwargs)
            marker.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
            os._exit(86)

        d6_native_executor._execute_d6_native_root_body = crash_after_root_result
    elif mode == "start-crash-prepared":
        original_prepare = D6ChildWorkflowPreparer.prepare_child_input

        def crash_after_prepare(self: Any, *args: Any, **kwargs: Any) -> Any:
            result = original_prepare(self, *args, **kwargs)
            if not marker.exists():
                marker.write_text("prepared", encoding="ascii")
                os._exit(86)
            return result

        D6ChildWorkflowPreparer.prepare_child_input = crash_after_prepare
    elif mode == "start-crash-mutation":
        original_apply = d6_variable_runtime._apply_step_body

        def crash_after_child_apply(
            checkpoint_context_json: str,
            payload: dict[str, Any],
            node_id: str,
            iteration_vector: list[int],
            execution_key: str,
        ) -> dict[str, Any]:
            result = original_apply(
                checkpoint_context_json, payload, node_id, iteration_vector, execution_key
            )
            context = json.loads(checkpoint_context_json)
            if (
                context["checkpoint_identity"].get("execution_kind") == "d6-child-v1"
                and not marker.exists()
            ):
                marker.write_text("mutation-applied", encoding="ascii")
                os._exit(86)
            return result

        d6_variable_runtime._apply_step_body = crash_after_child_apply
    elif mode == "start-crash-receipt":
        original_factory = d6_native_executor._receipt_step

        def crash_before_receipt(step_name: str) -> Any:
            step = original_factory(step_name)

            def invoke(*args: Any, **kwargs: Any) -> Any:
                if not marker.exists():
                    marker.write_text("child-result-joined", encoding="ascii")
                    os._exit(86)
                return step(*args, **kwargs)

            return invoke

        d6_native_executor._receipt_step = crash_before_receipt
    elif mode == "start-crash-after-receipt":
        original_factory = d6_native_executor._receipt_step
        receipt_count = 0

        def crash_after_receipt(step_name: str) -> Any:
            step = original_factory(step_name)

            def invoke(*args: Any, **kwargs: Any) -> Any:
                nonlocal receipt_count
                result = step(*args, **kwargs)
                receipt_count += 1
                if receipt_count == 2:
                    marker.write_text("child-receipt-committed", encoding="ascii")
                    os._exit(86)
                return result

            return invoke

        d6_native_executor._receipt_step = crash_after_receipt

    git_test = bootstrap.get("git_observation_test")
    if isinstance(git_test, dict):
        from codex_bridge.workflows import d6_git_runtime

        calls_path = root_directory / "git-observation-call-count.txt"
        mutation_marker = root_directory / "git-observation-mutated.txt"
        workspace = Path(json.loads(bootstrap["manifest_json"])["workspace_root"])
        original_observe = d6_git_runtime.observe_git_state

        def observe_and_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = original_observe(*args, **kwargs)
            count = int(calls_path.read_text(encoding="ascii")) if calls_path.exists() else 0
            count += 1
            calls_path.write_text(str(count), encoding="ascii")
            if git_test.get("commit_after_first_observation") is True and count == 1:
                (workspace / "after-first-observation.txt").write_text(
                    "committed after first observation\n", encoding="utf-8"
                )
                subprocess.run(
                    ["git", "add", "--", "after-first-observation.txt"],
                    cwd=workspace,
                    check=True,
                    capture_output=True,
                    shell=False,
                )
                subprocess.run(
                    ["git", "commit", "--quiet", "-m", "after first observation"],
                    cwd=workspace,
                    check=True,
                    capture_output=True,
                    shell=False,
                )
                mutation_marker.write_text("committed", encoding="ascii")
            return result

        d6_git_runtime.observe_git_state = observe_and_record

        if (
            mode == "start-git-checkpoint-crash"
            and git_test.get("crash_after_first_checkpoint") is True
            and not marker.exists()
        ):
            original_execute_step = d6_native_executor.Interpreter._execute_step

            def crash_after_git_checkpoint(self: Any, *args: Any, **kwargs: Any) -> Any:
                result = original_execute_step(self, *args, **kwargs)
                operation = args[2] if len(args) > 2 else kwargs.get("operation")
                task_spec = args[3] if len(args) > 3 else kwargs.get("task_spec")
                if (
                    operation == "call"
                    and isinstance(task_spec, dict)
                    and task_spec.get("call") == "codexbridge-git"
                    and not marker.exists()
                ):
                    marker.write_text("checkpoint returned", encoding="ascii")
                    os._exit(86)
                return result

            d6_native_executor.Interpreter._execute_step = crash_after_git_checkpoint

    commit_test = bootstrap.get("git_commit_test")
    if isinstance(commit_test, dict):
        from codex_bridge.workflows import d6_git_commit_runtime

        event_path = root_directory / "git-commit-step-events.jsonl"
        original_inspect = d6_git_commit_runtime.inspect_staged_index
        original_prepare = d6_git_commit_runtime.prepare_staged_commit
        original_apply = d6_git_commit_runtime.apply_prepared_commit
        apply_calls = 0

        def record(event: dict[str, Any]) -> None:
            with event_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")

        def inspect_and_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = original_inspect(*args, **kwargs)
            record(
                {
                    "phase": "inspect_index",
                    "ok": result.get("ok"),
                    "staged_count": len(result.get("staged_paths", [])),
                }
            )
            return result

        def prepare_and_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = original_prepare(*args, **kwargs)
            record(
                {
                    "phase": "prepare",
                    "ok": result.get("ok"),
                    "status": result.get("status"),
                    "candidate_oid": result.get("candidate_oid"),
                    "prepared_digest": result.get("prepared_digest"),
                }
            )
            return result

        def apply_and_record(prepared: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal apply_calls
            result = original_apply(prepared, *args, **kwargs)
            apply_calls += 1
            record(
                {
                    "phase": "apply",
                    "ok": result.get("ok"),
                    "status": result.get("status"),
                    "candidate_oid": prepared.get("candidate_oid")
                    if isinstance(prepared, dict)
                    else None,
                }
            )
            if (
                mode == "start-git-commit-crash-after-apply"
                and commit_test.get("crash_after_first_apply") is True
                and apply_calls == 1
                and result.get("ok") is True
            ):
                Path(marker_path).write_text(
                    "ref-applied-before-apply-step-checkpoint", encoding="ascii"
                )
                os._exit(86)
            return result

        d6_git_commit_runtime.inspect_staged_index = inspect_and_record
        d6_git_commit_runtime.prepare_staged_commit = prepare_and_record
        d6_git_commit_runtime.apply_prepared_commit = apply_and_record

    stage_test = bootstrap.get("git_stage_test")
    if isinstance(stage_test, dict):
        from codex_bridge.workflows import d6_git_stage_runtime

        event_path = root_directory / "git-stage-step-events.jsonl"
        original_prepare_stage = d6_git_stage_runtime.prepare_stage_paths
        original_apply_stage = d6_git_stage_runtime.apply_prepared_stage
        apply_calls = 0

        def record_stage(event: dict[str, Any]) -> None:
            with event_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")

        def prepare_stage_and_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = original_prepare_stage(*args, **kwargs)
            record_stage(
                {
                    "phase": "prepare",
                    "ok": result.get("ok"),
                    "status": result.get("status"),
                    "prepared_digest": result.get("prepared_digest"),
                    "after_index_fingerprint": result.get("after_index_fingerprint"),
                }
            )
            return result

        def apply_stage_and_record(prepared: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal apply_calls
            result = original_apply_stage(prepared, *args, **kwargs)
            apply_calls += 1
            record_stage(
                {
                    "phase": "apply",
                    "ok": result.get("ok"),
                    "status": result.get("status"),
                    "prepared_digest": prepared.get("prepared_digest")
                    if isinstance(prepared, dict)
                    else None,
                }
            )
            if (
                mode == "start-git-stage-crash-after-apply"
                and stage_test.get("crash_after_first_apply") is True
                and apply_calls == 1
                and result.get("ok") is True
            ):
                Path(marker_path).write_text(
                    "index-updated-before-apply-step-checkpoint", encoding="ascii"
                )
                os._exit(86)
            return result

        d6_git_stage_runtime.prepare_stage_paths = prepare_stage_and_record
        d6_git_stage_runtime.apply_prepared_stage = apply_stage_and_record

    push_test = bootstrap.get("git_push_test")
    if isinstance(push_test, dict):
        from codex_bridge.workflows import d6_git_push_runtime, git_push

        event_path = root_directory / "git-push-step-events.jsonl"
        original_prepare_push = d6_git_push_runtime.prepare_push_commit
        original_apply_push = d6_git_push_runtime.apply_prepared_push
        original_run = git_push._run
        apply_calls = 0

        def record_push(event: dict[str, Any]) -> None:
            with event_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")

        def prepare_push_and_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = original_prepare_push(*args, **kwargs)
            record_push(
                {
                    "phase": "prepare",
                    "ok": result.get("ok"),
                    "status": result.get("status"),
                    "error": result.get("error"),
                    "prepared_digest": result.get("prepared_digest"),
                    "candidate_oid": result.get("candidate_oid"),
                }
            )
            return result

        def run_and_record(args: list[str], **kwargs: Any) -> Any:
            result = original_run(args, **kwargs)
            if args and args[0] == "push":
                record_push({"phase": "push-command", "returncode": result.returncode})
            return result

        def apply_push_and_record(prepared: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal apply_calls
            result = original_apply_push(prepared, *args, **kwargs)
            apply_calls += 1
            record_push(
                {
                    "phase": "apply",
                    "ok": result.get("ok"),
                    "status": result.get("status"),
                    "prepared_digest": prepared.get("prepared_digest")
                    if isinstance(prepared, dict)
                    else None,
                }
            )
            if (
                mode == "start-git-push-crash-after-apply"
                and push_test.get("crash_after_first_apply") is True
                and apply_calls == 1
                and result.get("ok") is True
            ):
                Path(marker_path).write_text(
                    "remote-updated-before-apply-step-checkpoint", encoding="ascii"
                )
                os._exit(86)
            return result

        d6_git_push_runtime.prepare_push_commit = prepare_push_and_record
        d6_git_push_runtime.apply_prepared_push = apply_push_and_record
        git_push._run = run_and_record


def _read_bootstrap(path: Path) -> tuple[str, str]:
    value = json.loads(path.read_text(encoding="utf-8"))
    return value["manifest_json"], value["anchor_json"]


def _main() -> None:
    mode, root_directory_text, bootstrap_text, *extra = sys.argv[1:]
    root_directory = Path(root_directory_text)
    bootstrap = json.loads(Path(bootstrap_text).read_text(encoding="utf-8"))
    manifest_json = bootstrap["manifest_json"]
    anchor_json = bootstrap["anchor_json"]
    manifest = json.loads(manifest_json)
    if mode in {"start-agent-d7-i4", "start-agent-d7-i4-unauthorized"}:
        if not extra:
            raise ValueError("D7-I4 fake provider state path is required")
        from d7_i4_fake_agent import install_d7_i4_fake_agent_provider

        install_d7_i4_fake_agent_provider(
            extra[0],
            bootstrap["agent_authority_json"],
            unauthorized_issue_b=mode == "start-agent-d7-i4-unauthorized",
        )
    if mode in {
        "start-agent",
        "start-agent-uncertain",
        "start-agent-crash-after-receipt",
        "start-agent-blocked",
        "start-agent-observe-blocked",
        "start-agent-recipe",
        "start-agent-recipe-review-skip",
        "start-agent-recipe-invalid-review",
        "start-agent-d7-i2",
        "start-agent-d7-i2-unknown",
        "recover-agent",
    }:
        if not extra:
            raise ValueError("fake provider state path is required")
        _install_fake_agent_provider(
            extra[0],
            bootstrap["agent_authority_json"],
            uncertain=mode == "start-agent-uncertain",
            crash_after_dispatch_receipt=mode == "start-agent-crash-after-receipt",
            recipe_response_mode=(
                "review-skip"
                if mode == "start-agent-recipe-review-skip"
                else "review-invalid"
                if mode == "start-agent-recipe-invalid-review"
                else "repair-review"
                if mode == "start-agent-recipe"
                else "d7-i2-unknown"
                if mode == "start-agent-d7-i2-unknown"
                else "d7-i2"
                if mode == "start-agent-d7-i2"
                else None
            ),
            block_preflight_directory=extra[1]
            if mode == "start-agent-blocked" and len(extra) > 1
            else None,
            block_observation_directory=(
                extra[1] if mode == "start-agent-observe-blocked" and len(extra) > 1 else None
            ),
        )
        if mode == "start-agent-blocked" and len(extra) < 2:
            raise ValueError("fake preflight gate directory is required")
        if mode == "start-agent-observe-blocked" and len(extra) < 2:
            raise ValueError("fake observation gate directory is required")
    database = root_directory / "dbos.sqlite"
    _install_fault_injection(
        mode,
        extra[0] if extra else "",
        bootstrap=bootstrap,
        root_directory=root_directory,
    )
    DBOS(config=_dbos_config(database))
    try:
        DBOS.launch()
        if mode == "initialize-only":
            return
        if mode in {
            "start",
            "start-agent",
            "start-agent-uncertain",
            "start-agent-crash-after-receipt",
            "start-agent-blocked",
            "start-agent-observe-blocked",
            "start-agent-recipe",
            "start-agent-recipe-review-skip",
            "start-agent-recipe-invalid-review",
            "start-agent-d7-i2",
            "start-agent-d7-i2-unknown",
            "start-agent-d7-i4",
            "start-agent-d7-i4-unauthorized",
            "start-crash",
            "start-crash-prepared",
            "start-crash-mutation",
            "start-crash-receipt",
            "start-crash-after-receipt",
            "start-git-checkpoint-crash",
            "start-git-commit-crash-after-apply",
            "start-git-stage-crash-after-apply",
            "start-git-push-crash-after-apply",
            "start-wrong-root-id",
        }:
            requested_root_id = manifest["workflow_id"]
            if mode == "start-wrong-root-id":
                if not extra:
                    raise ValueError("wrong workflow id is required")
                requested_root_id = extra[0]
            root_arguments = (
                str(root_directory),
                manifest_json,
                anchor_json,
                bootstrap.get("agent_authority_json"),
            )
            allowed_roots = bootstrap.get("allowed_roots")
            if type(allowed_roots) is list:
                root_arguments += (allowed_roots,)
            with SetWorkflowID(requested_root_id):
                handle = DBOS.start_workflow(
                    execute_d6_native_root_workflow,
                    *root_arguments,
                )
            if handle.workflow_id != requested_root_id:
                raise RuntimeError("DBOS returned an unexpected root workflow ID")
            result = handle.get_result()
            print("D6_I3A_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
            return
        if mode in {"recover", "recover-count-prepared", "recover-agent"}:
            result = DBOS.retrieve_workflow(manifest["workflow_id"]).get_result()
            print("D6_I3A_RESULT=" + json.dumps(result, separators=(",", ":")), flush=True)
            return
        if mode == "start-child-top-level":
            if not extra:
                raise ValueError("prepared input path is required")
            prepared_json = Path(extra[0]).read_text(encoding="utf-8")
            prepared = json.loads(prepared_json)
            binding = prepared["binding"]
            with SetWorkflowID(binding["child_workflow_id"]):
                handle = DBOS.start_workflow(
                    execute_d6_native_child_workflow,
                    str(root_directory),
                    manifest_json,
                    anchor_json,
                    prepared_json,
                )
            if handle.workflow_id != binding["child_workflow_id"]:
                raise RuntimeError("DBOS returned an unexpected child workflow ID")
            handle.get_result()
            raise RuntimeError("top-level child unexpectedly passed parent verification")
        raise ValueError("unsupported worker mode")
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=5)


if __name__ == "__main__":
    _main()
