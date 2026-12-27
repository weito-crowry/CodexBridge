"""Durable D6 execution and reconciliation for the strict command node."""

from __future__ import annotations

import base64
import binascii
import re
import sqlite3
from functools import cache
from pathlib import Path
from typing import Any

from dbos import DBOS

from ..paths import AllowedPathPolicy, PathPolicyError
from .command_node import (
    DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES,
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    run_local_command,
    valid_command_arguments,
)
from .contracts import MAX_OUTPUT_BYTES, canonical_json, parse_strict_json, sha256_json
from .d6_git_runtime import (
    D6GitObservationRuntimeError,
    _verify_execution_identity,
    verify_d6_git_workspace_authority,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_STEP_DOMAIN = "codexbridge-d6-command-step-v1"
_OPERATION_DOMAIN = "codexbridge-d6-command-operation-v1"
_PREPARED_DOMAIN = "codexbridge-d6-command-prepared-v1"
_ENVELOPE_KEYS = frozenset(
    {
        "version",
        "phase",
        "execution_identity_json",
        "source_sha256",
        "contract_sha256",
        "binding_digest",
        "graph_sha256",
        "node_pointer",
        "iteration_vector",
        "task_name",
        "task_identity",
        "task_spec_sha256",
        "arguments",
        "arguments_sha256",
        "workspace_sha256",
        "allowed_roots_sha256",
        "operation_identity_digest",
        "prepared_digest",
        "result_json",
        "result_sha256",
    }
)
_PREPARE_FAILURES = frozenset({"cwd_invalid", "cwd_outside_allowed_root", "workspace_invalid"})
_APPLY_STATUSES = frozenset({"completed", "timeout", "launch_failed", "interrupted", "unknown"})
_APPLY_ERRORS = frozenset(
    {
        None,
        "timeout",
        "launch_failed",
        "interrupted",
        "execution_response_lost",
        "output_read_failed",
        "process_exit_unavailable",
        "process_tree_cleanup_failed",
    }
)


class D6CommandRuntimeError(D6GitObservationRuntimeError):
    """A D6 command checkpoint or execution identity is invalid."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, "D6 command checkpoint is invalid or unavailable")


def _logical_identity(
    identity: dict[str, Any], node_pointer: str, iteration_vector: list[int]
) -> dict[str, Any]:
    return {
        "execution_kind": identity["execution_kind"],
        "run_id": identity["run_id"],
        "workflow_id": identity["workflow_id"],
        "node_pointer": node_pointer,
        "iteration_vector": iteration_vector,
    }


def _operation_identity_digest(logical_identity: dict[str, Any]) -> str:
    return sha256_json({"domain": _OPERATION_DOMAIN, "identity": logical_identity})


def _step_name(phase: str, logical_identity: dict[str, Any]) -> str:
    if phase not in {"prepare", "apply"}:
        raise D6CommandRuntimeError()
    digest = sha256_json({"domain": _STEP_DOMAIN, "phase": phase, "identity": logical_identity})
    return f"d6-command-{phase}-{digest}"


@cache
def _command_step(step_name: str) -> Any:
    return DBOS.step(name=step_name)(_command_step_body)


def _parse_canonical_json(value: object) -> Any:
    if type(value) is not str:
        raise D6CommandRuntimeError()
    try:
        parsed = parse_strict_json(value)
        if canonical_json(parsed) != value:
            raise D6CommandRuntimeError()
        return parsed
    except D6CommandRuntimeError:
        raise
    except Exception:
        raise D6CommandRuntimeError() from None


def _valid_digest(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _prepare_result(
    arguments: dict[str, Any],
    *,
    workspace_root: str,
    roots: tuple[str, ...],
    operation_identity_digest: str,
) -> tuple[dict[str, Any], str | None]:
    try:
        requested_cwd = arguments.get("cwd", workspace_root)
        cwd = AllowedPathPolicy(roots).validate_cwd(requested_cwd)
    except PathPolicyError as error:
        reason = (
            "cwd_outside_allowed_root"
            if error.category == "cwd_outside_allowed_root"
            else "cwd_invalid"
        )
        return {
            "version": 1,
            "ok": False,
            "status": "precondition_failed",
            "operation": "execute",
            "operation_identity_digest": operation_identity_digest,
            "error": reason,
        }, None
    arguments_sha256 = sha256_json(arguments)
    prepared_payload = {
        "domain": _PREPARED_DOMAIN,
        "operation_identity_digest": operation_identity_digest,
        "arguments_sha256": arguments_sha256,
        "cwd_sha256": sha256_json(cwd),
    }
    prepared_digest = sha256_json(prepared_payload)
    return {
        "version": 1,
        "ok": True,
        "status": "prepared",
        "operation": "execute",
        "operation_identity_digest": operation_identity_digest,
        "arguments_sha256": arguments_sha256,
        "cwd_sha256": sha256_json(cwd),
        "prepared_digest": prepared_digest,
        "error": None,
    }, cwd


def _stored_result(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 1,
        "ok": result["ok"],
        "status": result["status"],
        "exit_code": result["exit_code"],
        "stdout_base64": base64.b64encode(result["stdout"].encode("utf-8")).decode("ascii"),
        "stderr_base64": base64.b64encode(result["stderr"].encode("utf-8")).decode("ascii"),
        "duration_ms": result["duration_ms"],
        "stdout_truncated": result["stdout_truncated"],
        "stderr_truncated": result["stderr_truncated"],
        "error": result["error"],
    }


def _public_result(result: dict[str, Any]) -> dict[str, Any]:
    try:
        stdout = base64.b64decode(result["stdout_base64"], validate=True).decode("utf-8")
        stderr = base64.b64decode(result["stderr_base64"], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, KeyError, TypeError):
        raise D6CommandRuntimeError() from None
    return {
        "version": 1,
        "ok": result["ok"],
        "status": result["status"],
        "exit_code": result["exit_code"],
        "stdout": stdout,
        "stderr": stderr,
        "duration_ms": result["duration_ms"],
        "stdout_truncated": result["stdout_truncated"],
        "stderr_truncated": result["stderr_truncated"],
        "error": result["error"],
    }


def _verify_result(value: object, *, phase: str) -> dict[str, Any]:
    if type(value) is not dict or value.get("version") != 1:
        raise D6CommandRuntimeError()
    if phase == "prepare":
        if value.get("status") == "precondition_failed":
            if (
                set(value)
                != {"version", "ok", "status", "operation", "operation_identity_digest", "error"}
                or value.get("ok") is not False
                or value.get("operation") != "execute"
                or value.get("error") not in _PREPARE_FAILURES
                or not _valid_digest(value.get("operation_identity_digest"))
            ):
                raise D6CommandRuntimeError()
            return value
        expected = {
            "version",
            "ok",
            "status",
            "operation",
            "operation_identity_digest",
            "arguments_sha256",
            "cwd_sha256",
            "prepared_digest",
            "error",
        }
        if (
            set(value) != expected
            or value.get("ok") is not True
            or value.get("status") != "prepared"
            or value.get("operation") != "execute"
            or value.get("error") is not None
            or any(
                not _valid_digest(value.get(key))
                for key in (
                    "operation_identity_digest",
                    "arguments_sha256",
                    "cwd_sha256",
                    "prepared_digest",
                )
            )
        ):
            raise D6CommandRuntimeError()
        return value
    expected = {
        "version",
        "ok",
        "status",
        "exit_code",
        "stdout_base64",
        "stderr_base64",
        "duration_ms",
        "stdout_truncated",
        "stderr_truncated",
        "error",
    }
    if (
        phase != "apply"
        or set(value) != expected
        or value.get("status") not in _APPLY_STATUSES
        or type(value.get("ok")) is not bool
        or (value.get("error") not in _APPLY_ERRORS)
        or type(value.get("stdout_base64")) is not str
        or type(value.get("stderr_base64")) is not str
        or type(value.get("duration_ms")) is not int
        or value["duration_ms"] < 0
        or type(value.get("stdout_truncated")) is not bool
        or type(value.get("stderr_truncated")) is not bool
    ):
        raise D6CommandRuntimeError()
    if value["status"] == "completed":
        if type(value.get("exit_code")) is not int or value["ok"] != (value["exit_code"] == 0):
            raise D6CommandRuntimeError()
        if value.get("error") is not None:
            raise D6CommandRuntimeError()
    elif value.get("exit_code") is not None or value["ok"]:
        raise D6CommandRuntimeError()
    for key in ("stdout_base64", "stderr_base64"):
        try:
            decoded = base64.b64decode(value[key], validate=True)
        except (binascii.Error, ValueError):
            raise D6CommandRuntimeError() from None
        if base64.b64encode(decoded).decode("ascii") != value[key]:
            raise D6CommandRuntimeError()
    return value


def _command_db(root_directory: str) -> Path:
    try:
        root = Path(root_directory).resolve(strict=True)
        if not root.is_dir():
            raise D6CommandRuntimeError()
        database = root / "d6-command-operations.sqlite3"
        if database.exists() and database.resolve(strict=True).parent != root:
            raise D6CommandRuntimeError()
        return database
    except D6CommandRuntimeError:
        raise
    except Exception:
        raise D6CommandRuntimeError() from None


def _begin_operation(
    root_directory: str,
    *,
    operation_identity_digest: str,
    prepared_digest: str,
    arguments_sha256: str,
) -> tuple[str, dict[str, Any] | None]:
    database = _command_db(root_directory)
    try:
        with sqlite3.connect(database, timeout=30, isolation_level=None) as connection:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS d6_command_operations_v1 (
                    operation_identity_digest TEXT PRIMARY KEY,
                    prepared_digest TEXT NOT NULL,
                    arguments_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('started', 'completed')),
                    result_json TEXT,
                    result_sha256 TEXT
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT prepared_digest, arguments_sha256, state, result_json, result_sha256
                   FROM d6_command_operations_v1 WHERE operation_identity_digest = ?""",
                (operation_identity_digest,),
            ).fetchone()
            if row is None:
                connection.execute(
                    """INSERT INTO d6_command_operations_v1
                       (operation_identity_digest, prepared_digest, arguments_sha256, state)
                       VALUES (?, ?, ?, 'started')""",
                    (operation_identity_digest, prepared_digest, arguments_sha256),
                )
                connection.commit()
                return "started", None
            if row[0] != prepared_digest or row[1] != arguments_sha256:
                raise D6CommandRuntimeError()
            if row[2] == "started":
                connection.commit()
                return "unknown", None
            if (
                row[2] != "completed"
                or type(row[3]) is not str
                or row[4] != sha256_json(parse_strict_json(row[3]))
            ):
                raise D6CommandRuntimeError()
            result = parse_strict_json(row[3])
            result = _verify_result(result, phase="apply")
            connection.commit()
            return "completed", result
    except D6CommandRuntimeError:
        raise
    except Exception:
        raise D6CommandRuntimeError() from None


def _complete_operation(
    root_directory: str,
    *,
    operation_identity_digest: str,
    prepared_digest: str,
    arguments_sha256: str,
    result: dict[str, Any],
) -> None:
    encoded = canonical_json(result)
    try:
        with sqlite3.connect(
            _command_db(root_directory), timeout=30, isolation_level=None
        ) as connection:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """UPDATE d6_command_operations_v1
                   SET state = 'completed', result_json = ?, result_sha256 = ?
                   WHERE operation_identity_digest = ? AND prepared_digest = ?
                     AND arguments_sha256 = ? AND state = 'started'""",
                (
                    encoded,
                    sha256_json(result),
                    operation_identity_digest,
                    prepared_digest,
                    arguments_sha256,
                ),
            )
            if cursor.rowcount != 1:
                raise D6CommandRuntimeError()
            connection.commit()
    except D6CommandRuntimeError:
        raise
    except Exception:
        raise D6CommandRuntimeError() from None


def _unknown_result() -> dict[str, Any]:
    return {
        "version": 1,
        "ok": False,
        "status": "unknown",
        "exit_code": None,
        "stdout_base64": "",
        "stderr_base64": "",
        "duration_ms": 0,
        "stdout_truncated": False,
        "stderr_truncated": False,
        "error": "execution_response_lost",
    }


def _step_body(
    *,
    phase: str,
    root_directory: str,
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments_json: str,
    workspace_root: str,
    allowed_roots_json: str,
    operation_identity_digest: str,
    prepared_json: str | None = None,
) -> str:
    try:
        identity = _verify_execution_identity(
            execution_identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
        )
        arguments = _parse_canonical_json(arguments_json)
        roots_value = _parse_canonical_json(allowed_roots_json)
        if (
            not valid_command_arguments(arguments)
            or type(roots_value) is not list
            or type(node_pointer) is not str
            or not node_pointer.startswith("/do/")
            or type(iteration_vector) is not list
            or any(type(index) is not int or index < 0 for index in iteration_vector)
            or type(task_name) is not str
            or not task_name
            or type(task_identity) is not str
            or not task_identity
            or not _valid_digest(task_spec_sha256)
        ):
            raise D6CommandRuntimeError()
        roots = verify_d6_git_workspace_authority(workspace_root, roots_value)
        logical = _logical_identity(identity, node_pointer, iteration_vector)
        if operation_identity_digest != _operation_identity_digest(logical):
            raise D6CommandRuntimeError()
        if phase == "prepare":
            result, _cwd = _prepare_result(
                arguments,
                workspace_root=workspace_root,
                roots=roots,
                operation_identity_digest=operation_identity_digest,
            )
            prepared_digest = (
                result.get("prepared_digest") if result.get("status") == "prepared" else None
            )
        elif phase == "apply" and prepared_json is not None:
            prepared = _verify_result(_parse_canonical_json(prepared_json), phase="prepare")
            if prepared.get("status") != "prepared":
                raise D6CommandRuntimeError()
            prepared_result, cwd = _prepare_result(
                arguments,
                workspace_root=workspace_root,
                roots=roots,
                operation_identity_digest=operation_identity_digest,
            )
            if prepared_result != prepared or cwd is None:
                raise D6CommandRuntimeError()
            prepared_digest = prepared["prepared_digest"]
            state, completed = _begin_operation(
                root_directory,
                operation_identity_digest=operation_identity_digest,
                prepared_digest=prepared_digest,
                arguments_sha256=prepared["arguments_sha256"],
            )
            if state == "completed":
                if completed is None:
                    raise D6CommandRuntimeError()
                result = completed
            elif state == "unknown":
                result = _unknown_result()
            else:
                result = _stored_result(
                    run_local_command(
                        arguments["argv"],
                        cwd=cwd,
                        timeout_seconds=arguments.get(
                            "timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS
                        ),
                        output_limit_bytes=arguments.get(
                            "output_limit_bytes", DEFAULT_COMMAND_OUTPUT_LIMIT_BYTES
                        ),
                    )
                )
                result = _verify_result(result, phase="apply")
                _complete_operation(
                    root_directory,
                    operation_identity_digest=operation_identity_digest,
                    prepared_digest=prepared_digest,
                    arguments_sha256=prepared["arguments_sha256"],
                    result=result,
                )
        else:
            raise D6CommandRuntimeError()
        result = _verify_result(result, phase=phase)
        result_json = canonical_json(result)
        envelope = {
            "version": 1,
            "phase": phase,
            "execution_identity_json": execution_identity_json,
            "source_sha256": source_sha256,
            "contract_sha256": contract_sha256,
            "binding_digest": binding_digest,
            "graph_sha256": graph_sha256,
            "node_pointer": node_pointer,
            "iteration_vector": iteration_vector,
            "task_name": task_name,
            "task_identity": task_identity,
            "task_spec_sha256": task_spec_sha256,
            "arguments": arguments,
            "arguments_sha256": sha256_json(arguments),
            "workspace_sha256": sha256_json(workspace_root),
            "allowed_roots_sha256": sha256_json(roots_value),
            "operation_identity_digest": operation_identity_digest,
            "prepared_digest": prepared_digest,
            "result_json": result_json,
            "result_sha256": sha256_json(result),
        }
        encoded = canonical_json(envelope)
        if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise D6CommandRuntimeError()
        return encoded
    except D6CommandRuntimeError:
        raise
    except Exception:
        raise D6CommandRuntimeError() from None


def _command_step_body(*args: Any, **kwargs: Any) -> str:
    return _step_body(*args, **kwargs)


def _load_envelope(
    checkpoint_json: str,
    *,
    phase: str,
    execution_identity_json: str,
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: list[int],
    task_name: str,
    task_identity: str,
    task_spec_sha256: str,
    arguments: dict[str, Any],
    workspace_root: str,
    roots: tuple[str, ...],
    operation_identity_digest: str,
    prepared: dict[str, Any] | None = None,
) -> dict[str, Any]:
    checkpoint = _parse_canonical_json(checkpoint_json)
    if (
        type(checkpoint) is not dict
        or set(checkpoint) != _ENVELOPE_KEYS
        or checkpoint.get("version") != 1
        or checkpoint.get("phase") != phase
        or checkpoint.get("execution_identity_json") != execution_identity_json
        or checkpoint.get("source_sha256") != source_sha256
        or checkpoint.get("contract_sha256") != contract_sha256
        or checkpoint.get("binding_digest") != binding_digest
        or checkpoint.get("graph_sha256") != graph_sha256
        or checkpoint.get("node_pointer") != node_pointer
        or checkpoint.get("iteration_vector") != iteration_vector
        or checkpoint.get("task_name") != task_name
        or checkpoint.get("task_identity") != task_identity
        or checkpoint.get("task_spec_sha256") != task_spec_sha256
        or checkpoint.get("arguments") != arguments
        or checkpoint.get("arguments_sha256") != sha256_json(arguments)
        or checkpoint.get("workspace_sha256") != sha256_json(workspace_root)
        or checkpoint.get("allowed_roots_sha256") != sha256_json(list(roots))
        or checkpoint.get("operation_identity_digest") != operation_identity_digest
        or type(checkpoint.get("result_json")) is not str
        or len(checkpoint_json.encode("utf-8")) > MAX_OUTPUT_BYTES
    ):
        raise D6CommandRuntimeError()
    result = _verify_result(_parse_canonical_json(checkpoint["result_json"]), phase=phase)
    if checkpoint.get("result_sha256") != sha256_json(result):
        raise D6CommandRuntimeError()
    if phase == "prepare":
        expected_prepared_digest = (
            result.get("prepared_digest") if result.get("status") == "prepared" else None
        )
    elif phase == "apply" and prepared is not None:
        expected_prepared_digest = prepared.get("prepared_digest")
        if checkpoint.get("operation_identity_digest") != operation_identity_digest:
            raise D6CommandRuntimeError()
    else:
        raise D6CommandRuntimeError()
    if checkpoint.get("prepared_digest") != expected_prepared_digest:
        raise D6CommandRuntimeError()
    if phase == "apply":
        return _public_result(result)
    return result


def run_d6_command_action(
    *,
    root_directory: str,
    execution_identity: dict[str, Any],
    source_sha256: str,
    contract_sha256: str,
    binding_digest: str,
    graph_sha256: str,
    node_pointer: str,
    iteration_vector: tuple[int, ...],
    task_name: str,
    task_identity: str,
    task_spec: dict[str, Any],
    arguments: dict[str, Any],
    workspace_root: str,
    allowed_roots: tuple[str, ...],
) -> dict[str, Any]:
    try:
        if not valid_command_arguments(arguments):
            raise D6CommandRuntimeError()
        roots = verify_d6_git_workspace_authority(workspace_root, allowed_roots)
        identity_json = canonical_json(execution_identity)
        identity = _verify_execution_identity(
            identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
        )
        vector = list(iteration_vector)
        logical = _logical_identity(identity, node_pointer, vector)
        operation_digest = _operation_identity_digest(logical)
        arguments_json = canonical_json(arguments)
        roots_json = canonical_json(list(roots))
        common = {
            "root_directory": root_directory,
            "execution_identity_json": identity_json,
            "source_sha256": source_sha256,
            "contract_sha256": contract_sha256,
            "binding_digest": binding_digest,
            "graph_sha256": graph_sha256,
            "node_pointer": node_pointer,
            "iteration_vector": vector,
            "task_name": task_name,
            "task_identity": task_identity,
            "task_spec_sha256": sha256_json(task_spec),
            "arguments_json": arguments_json,
            "workspace_root": workspace_root,
            "allowed_roots_json": roots_json,
            "operation_identity_digest": operation_digest,
        }
        prepare_phase = "prepare"
        prepare_json = _command_step(_step_name(prepare_phase, logical))(
            phase=prepare_phase, **common
        )
        prepared_result = _load_envelope(
            prepare_json,
            phase=prepare_phase,
            execution_identity_json=identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=sha256_json(task_spec),
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
        )
        if prepared_result.get("status") != "prepared" or prepared_result.get("ok") is not True:
            return prepared_result
        apply_phase = "apply"
        apply_json = _command_step(_step_name(apply_phase, logical))(
            phase=apply_phase,
            prepared_json=canonical_json(prepared_result),
            **common,
        )
        return _load_envelope(
            apply_json,
            phase=apply_phase,
            execution_identity_json=identity_json,
            source_sha256=source_sha256,
            contract_sha256=contract_sha256,
            binding_digest=binding_digest,
            graph_sha256=graph_sha256,
            node_pointer=node_pointer,
            iteration_vector=vector,
            task_name=task_name,
            task_identity=task_identity,
            task_spec_sha256=sha256_json(task_spec),
            arguments=arguments,
            workspace_root=workspace_root,
            roots=roots,
            operation_identity_digest=operation_digest,
            prepared=prepared_result,
        )
    except D6CommandRuntimeError:
        raise
    except D6GitObservationRuntimeError:
        raise D6CommandRuntimeError() from None
    except Exception:
        raise D6CommandRuntimeError() from None


__all__ = ["D6CommandRuntimeError", "run_d6_command_action"]
