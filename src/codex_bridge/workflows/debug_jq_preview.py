"""Resource-bounded jq previews over immutable PRE inspection snapshots."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .contracts import canonical_json
from .debug_inspection import (
    DebugInspectionAccessDenied,
    DebugInspectionResult,
    inspect_paused_debug_visit,
)
from .debug_session_store import DebugSessionStore
from .execution_checkpoints import ExecutionCheckpointRunBinding
from .workflow_compile_cache import has_jq_module_reference_candidate

_MAX_EXPRESSION_CHARS = 4_096
_MAX_EXPRESSION_TOKENS = 512
_MAX_EXPRESSION_NESTING = 64
_MAX_PREVIEW_RESULTS = 100
_MAX_PREVIEW_RESULT_BYTES = 262_144
_DEFAULT_TIMEOUT_SECONDS = 2.0
_WORKER_PATH = Path(__file__).with_name("debug_jq_preview_worker.py")
_WORKER_ENVIRONMENT_KEYS = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")
_FORBIDDEN_JQ_NAMES = frozenset(
    {
        "builtins",
        "def",
        "debug",
        "env",
        "foreach",
        "halt",
        "halt_error",
        "import",
        "include",
        "input",
        "inputs",
        "modulemeta",
        "now",
        "reduce",
        "range",
        "recurse",
        "repeat",
        "stderr",
        "until",
        "while",
    }
)
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[^\s]", re.ASCII)
_JQ_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z", re.ASCII)


@dataclass(frozen=True, slots=True, repr=False)
class JqPreviewResult:
    status: Literal["ok", "error"]
    outputs: tuple[Any, ...] = field(repr=False)
    error_code: str | None
    input_binding: str = "effective_input"
    variables_binding: str = "variables.phases.operation"

    def __repr__(self) -> str:
        return f"JqPreviewResult(status={self.status!r}, error_code={self.error_code!r})"


def preview_debug_snapshot(
    inspection: DebugInspectionResult,
    expression: str,
    *,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> JqPreviewResult:
    """Evaluate one pure jq preview with bounded input, output, and runtime."""
    if not inspection.available or inspection.snapshot is None:
        return _error("snapshot_unavailable")
    if type(expression) is not str:
        return _error("expression_invalid")
    error = _validate_expression(expression)
    if error is not None:
        return _error(error)
    if type(timeout_seconds) not in (int, float) or not 0.001 <= timeout_seconds <= 10.0:
        return _error("timeout_limit_invalid")
    try:
        snapshot = inspection.snapshot.data
        effective_input = snapshot["effective_input"]
        variables_container = snapshot["variables"]
        if type(variables_container) is not dict:
            return _error("jq_binding_unavailable")
        phases = variables_container.get("phases")
        if type(phases) is not dict:
            return _error("jq_binding_unavailable")
        variables = phases.get("operation")
        if type(variables) is not dict or any(
            type(name) is not str or _JQ_VARIABLE.fullmatch(name) is None for name in variables
        ):
            return _error("jq_binding_unavailable")
        canonical_json({"input": effective_input, "variables": variables})
    except Exception:
        return _error("snapshot_unavailable")

    request = canonical_json(
        {"expression": expression, "data": effective_input, "variables": variables}
    ).encode("utf-8")
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", str(_WORKER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_preview_child_environment(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            stdout, _ = process.communicate(request, timeout=float(timeout_seconds))
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            return _error("timeout")
        if process.returncode != 0 or len(stdout) > _MAX_PREVIEW_RESULT_BYTES + 1_024:
            return _error("evaluation_failed")
        response = json.loads(stdout.decode("utf-8"))
        if type(response) is not dict:
            return _error("evaluation_failed")
        status = response.get("status")
        if status != "ok":
            code = response.get("error_code")
            return _error(code if type(code) is str else "evaluation_failed")
        outputs = response.get("outputs")
        if type(outputs) is not list or len(outputs) > _MAX_PREVIEW_RESULTS:
            return _error("output_limit_exceeded")
        try:
            _bounded_outputs_json(outputs)
        except _OutputLimitExceeded:
            return _error("output_limit_exceeded")
        except Exception:
            return _error("evaluation_failed")
        return JqPreviewResult("ok", tuple(outputs), None)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return _error("evaluation_failed")
    finally:
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.communicate()
            except OSError:
                pass


def _preview_child_environment() -> dict[str, str]:
    environment = {"PATH": os.defpath}
    for key in _WORKER_ENVIRONMENT_KEYS:
        value = os.environ.get(key)
        if value is not None:
            environment[key] = value
    return environment


def preview_paused_debug_visit(
    run_directory: Path,
    binding: ExecutionCheckpointRunBinding,
    *,
    target_workflow_id: str,
    visit_key: str,
    expected_revision: int,
    expression: str,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> JqPreviewResult:
    """Inspect, preview, then recheck that the same visit is still paused."""
    try:
        inspection = inspect_paused_debug_visit(
            run_directory,
            binding,
            target_workflow_id=target_workflow_id,
            visit_key=visit_key,
            expected_revision=expected_revision,
        )
    except DebugInspectionAccessDenied:
        return _error("visit_not_paused")
    preview = preview_debug_snapshot(inspection, expression, timeout_seconds=timeout_seconds)
    try:
        current = DebugSessionStore.open_read_only(
            run_directory,
            binding,
            target_workflow_id=target_workflow_id,
        ).read_paused_boundary_visit(visit_key, expected_revision=expected_revision)
    except Exception:
        return _error("visit_not_paused")
    if (
        inspection.snapshot is not None
        and current.identity_sha256 != inspection.snapshot.identity_sha256
    ):
        return _error("visit_not_paused")
    return preview


def _validate_expression(expression: str) -> str | None:
    if not expression.strip() or len(expression) > _MAX_EXPRESSION_CHARS:
        return "expression_limit_exceeded"
    if _has_unescaped_jq_interpolation(expression):
        return "expression_unsafe"
    code = _code_without_strings_or_comments(expression)
    if has_jq_module_reference_candidate(code):
        return "expression_unsafe"
    if re.search(r"\$ENV\b", code, re.ASCII):
        return "expression_unsafe"
    if _contains_forbidden_name(code):
        return "expression_unsafe"
    tokens = _TOKEN.findall(code)
    if len(tokens) > _MAX_EXPRESSION_TOKENS:
        return "expression_limit_exceeded"
    nesting = 0
    maximum = 0
    for token in tokens:
        if token in "([{":
            nesting += 1
            maximum = max(maximum, nesting)
        elif token in ")]}":
            nesting -= 1
            if nesting < 0:
                return None
    if maximum > _MAX_EXPRESSION_NESTING:
        return "expression_limit_exceeded"
    return None


def _has_unescaped_jq_interpolation(expression: str) -> bool:
    in_string = False
    in_comment = False
    index = 0
    while index < len(expression):
        character = expression[index]
        if in_comment:
            if character == "\n":
                in_comment = False
            index += 1
            continue
        if in_string:
            if character == "\\":
                if index + 1 < len(expression) and expression[index + 1] == "\\":
                    index += 2
                    continue
                if index + 1 < len(expression) and expression[index + 1] == "(":
                    return True
                index += 2
                continue
            if character == '"':
                in_string = False
            index += 1
            continue
        if character == "#":
            in_comment = True
        elif character == '"':
            in_string = True
        index += 1
    return False


def _contains_forbidden_name(code: str) -> bool:
    for name in _FORBIDDEN_JQ_NAMES:
        for match in re.finditer(rf"\b{re.escape(name)}\b", code, re.IGNORECASE | re.ASCII):
            before = code[: match.start()].rstrip()
            if before.endswith(("$", ".")):
                continue
            return True
    return False


def _code_without_strings_or_comments(expression: str) -> str:
    output: list[str] = []
    in_string = False
    escaped = False
    in_comment = False
    for character in expression:
        if in_comment:
            if character == "\n":
                in_comment = False
                output.append("\n")
            else:
                output.append(" ")
            continue
        if in_string:
            output.append(" ")
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
            output.append(" ")
        elif character == "#":
            in_comment = True
            output.append(" ")
        else:
            output.append(character)
    return "".join(output)


def _bounded_outputs_json(outputs: list[Any]) -> str:
    if type(outputs) is not list or len(outputs) > _MAX_PREVIEW_RESULTS:
        raise _OutputLimitExceeded()
    nodes = 0

    def check(value: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > 10_000 or depth > 32:
            raise _OutputLimitExceeded()
        if value is None or type(value) in (bool, int):
            return
        if type(value) is float:
            if not math.isfinite(value):
                raise ValueError
            return
        if type(value) is str:
            if len(value) > 65_536:
                raise _OutputLimitExceeded()
            return
        if type(value) is list:
            if len(value) > 1_000:
                raise _OutputLimitExceeded()
            for child in value:
                check(child, depth + 1)
            return
        if type(value) is dict:
            if len(value) > 1_000 or any(type(key) is not str for key in value):
                raise _OutputLimitExceeded()
            for child in value.values():
                check(child, depth + 1)
            return
        raise ValueError

    check(outputs, 0)
    encoded = canonical_json(outputs)
    if len(encoded.encode("utf-8")) > _MAX_PREVIEW_RESULT_BYTES:
        raise _OutputLimitExceeded()
    return encoded


class _OutputLimitExceeded(Exception):
    pass


def _error(code: str) -> JqPreviewResult:
    allowed = {
        "expression_invalid",
        "expression_limit_exceeded",
        "expression_unsafe",
        "timeout_limit_invalid",
        "jq_binding_unavailable",
        "snapshot_unavailable",
        "visit_not_paused",
        "timeout",
        "syntax_error",
        "evaluation_error",
        "evaluation_failed",
        "output_limit_exceeded",
    }
    return JqPreviewResult("error", (), code if code in allowed else "evaluation_failed")
