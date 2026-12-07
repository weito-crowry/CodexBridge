from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any


def _field(prompt: str, label: str) -> str:
    prefix = f"{label}: "
    return next(line[len(prefix) :] for line in prompt.splitlines() if line.startswith(prefix))


def install_d7_i4_fake_agent_provider(
    state_path: str,
    authority_json: str,
    *,
    unauthorized_issue_b: bool = False,
) -> None:
    from codex_bridge.workflows import d6_agent_runtime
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
    workspace = Path(context.workspace)
    path_by_issue = {
        "issue-a": "src/issue_a.py",
        "issue-b": "src/issue_b.py",
        "issue-c": "src/issue_c.py",
    }

    class FakeAgentProvider:
        def __init__(self) -> None:
            self.responses: dict[str, str] = {}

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
                ),
                endpoint=context.endpoint,
                workspace=context.workspace,
            )

        def prepare(
            self, request: AgentRequest, target_context: TargetContext
        ) -> PreparedProviderRequest:
            if target_context != context:
                raise ValueError("wrong fake target context")
            return PreparedProviderRequest(request, target_context)

        def preflight(self, request: Any) -> None:
            del request

        def _respond(self, prompt: str) -> dict[str, Any]:
            issue_id = _field(prompt, "Issue ID")
            attempt = int(_field(prompt, "Attempt number"))
            operation = _field(prompt, "Operation")
            if issue_id not in path_by_issue:
                raise ValueError("unknown D7-I4 issue id")
            relative_path = path_by_issue[issue_id]

            if operation == "repair":
                if unauthorized_issue_b and issue_id == "issue-b":
                    (workspace / "src" / "unauthorized.txt").write_text(
                        "unauthorized change\n", encoding="utf-8"
                    )
                else:
                    content = (
                        "incomplete\n" if issue_id == "issue-a" and attempt == 1 else "accepted\n"
                    )
                    (workspace / relative_path).write_text(content, encoding="utf-8")
                return {
                    "version": 1,
                    "summary": "Deterministic isolated fake repair edit.",
                    "changed_files": [relative_path],
                    "test_files_changed": False,
                }

            if operation == "verification":
                command_id = _field(prompt, "Command ID")
                command = _field(prompt, "Exact command")
                expected_id = f"d7-i4-verify-{issue_id}"
                expected_command = f"python tests/d7_i4_verify_fixture.py {issue_id}"
                if command_id != expected_id or command != expected_command:
                    return {
                        "version": 1,
                        "executed": False,
                        "command_id": command_id,
                        "command": command,
                        "exit_code": None,
                        "summary": "The requested command did not match the fixed fixture command.",
                        "evidence_ref": f"fake-provider:verification:{issue_id}:{attempt}",
                        "unverifiable_reason": "fixed_fixture_command_mismatch",
                    }
                completed = subprocess.run(
                    [sys.executable, "tests/d7_i4_verify_fixture.py", issue_id],
                    cwd=workspace,
                    capture_output=True,
                    text=True,
                    check=False,
                    shell=False,
                )
                with sqlite3.connect(state_path) as connection:
                    connection.execute(
                        "INSERT INTO verification_runs VALUES (?, ?, ?, ?, ?)",
                        (issue_id, attempt, command_id, command, completed.returncode),
                    )
                return {
                    "version": 1,
                    "executed": True,
                    "command_id": command_id,
                    "command": command,
                    "exit_code": completed.returncode,
                    "summary": "The fixed fixture verification command was executed.",
                    "evidence_ref": f"fixture:verification:{issue_id}:{attempt}",
                    "unverifiable_reason": None,
                }

            if operation == "review":
                diff_command = _field(prompt, "Exact read-only command")
                expected_diff_command = f"git diff -- {relative_path}"
                if diff_command != expected_diff_command:
                    return {
                        "version": 1,
                        "verdict": "UNKNOWN",
                        "reason": (
                            "The requested diff command did not match the fixed fixture command."
                        ),
                        "findings": [
                            {
                                "code": "FIXED_DIFF_COMMAND_MISMATCH",
                                "message": "The review command was outside the fixture allowlist.",
                                "evidence_ref": f"fixture:review:{issue_id}:{attempt}",
                            }
                        ],
                    }
                status = subprocess.run(
                    ["git", "status", "--porcelain=v1", "--untracked-files=all"],
                    cwd=workspace,
                    capture_output=True,
                    check=False,
                    shell=False,
                )
                diff = subprocess.run(
                    ["git", "diff", "--", relative_path],
                    cwd=workspace,
                    capture_output=True,
                    check=False,
                    shell=False,
                )
                if status.returncode != 0 or diff.returncode != 0:
                    verdict = "UNKNOWN"
                    code = "FIXTURE_GIT_READ_FAILED"
                    message = "The fixed read-only Git inspection failed."
                else:
                    actual_text = (workspace / relative_path).read_text(encoding="utf-8")
                    accepted = actual_text == "accepted\n" and bool(diff.stdout)
                    verdict = "OK" if accepted else "NG"
                    code = "REVIEW_ACCEPTED_CHANGE" if accepted else "REVIEW_INCOMPLETE_CHANGE"
                    message = "The fixed Git status and diff were inspected."
                with sqlite3.connect(state_path) as connection:
                    connection.execute(
                        "INSERT INTO review_runs VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            issue_id,
                            attempt,
                            diff_command,
                            verdict,
                            len(status.stdout),
                            len(diff.stdout),
                        ),
                    )
                return {
                    "version": 1,
                    "verdict": verdict,
                    "reason": message,
                    "findings": (
                        []
                        if verdict == "OK"
                        else [
                            {
                                "code": code,
                                "message": message,
                                "evidence_ref": f"fixture:review:{issue_id}:{attempt}",
                            }
                        ]
                    ),
                }
            raise ValueError(f"unsupported D7-I4 operation: {operation}")

        def dispatch(
            self, prepared: PreparedProviderRequest, client_request_id: str
        ) -> DispatchReceipt:
            handle = {
                "thread_id": f"thread-{client_request_id[-32:]}",
                "turn_id": f"turn-{client_request_id[-32:]}",
            }
            with sqlite3.connect(state_path) as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS dispatches "
                    "(client_request_id TEXT PRIMARY KEY, prompt TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS verification_runs "
                    "(issue_id TEXT, attempt INTEGER, command_id TEXT, command TEXT, "
                    "exit_code INTEGER)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS review_runs "
                    "(issue_id TEXT, attempt INTEGER, command TEXT, verdict TEXT, "
                    "status_size INTEGER, diff_size INTEGER)"
                )
                connection.execute(
                    "INSERT OR IGNORE INTO dispatches VALUES (?, ?)",
                    (client_request_id, prepared.prompt),
                )
            self.responses[handle["thread_id"]] = json.dumps(
                self._respond(prepared.prompt), separators=(",", ":")
            )
            return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

        def observe(self, handle: object, target_context: TargetContext) -> Observation:
            if target_context != context or type(handle) is not dict:
                raise ValueError("wrong fake observation context")
            return Observation(
                "COMPLETED",
                handle=handle,
                remote_state="completed",
                final_text=self.responses.get(handle["thread_id"], "{}"),
            )

        def interrupt(
            self,
            handle: object,
            target_context: TargetContext,
            client_request_id: str,
        ) -> DispatchReceipt:
            del client_request_id
            if target_context != context:
                raise ValueError("wrong fake observation context")
            return DispatchReceipt.accepted(handle=handle, remote_state="in_progress")

    provider = FakeAgentProvider()
    registry = ProviderRegistry({"codex": provider}, {"codex": "default"})
    d6_agent_runtime._build_d6_agent_runtime = lambda _port, _roots, _workspace: (
        provider,
        registry,
        context,
    )
