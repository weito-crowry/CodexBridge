"""Validation and rendering for Workflow root terminal messages."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agent_prompt import (
    AgentPromptError,
    parse_prompt_template,
    render_prompt_template,
    validate_prompt_bindings,
)
from .workflow_compile_cache import compile_static_jq_expression

TERMINAL_MESSAGE_METADATA_KEY = "codexbridge-terminal-message"
MAX_TERMINAL_MESSAGE_BYTES = 16 * 1024

_VARIABLE_NAMES = frozenset({"input", "result", "business_status", "workflow_id", "run_id"})
_DISALLOWED_JQ_TOKENS = frozenset(
    {"env", "input", "inputs", "debug", "stderr", "include", "import", "module"}
)
_UNSAFE_VARIABLE = re.compile(r"\$\s*ENV\b", re.ASCII)
_IDENTIFIER_START = re.compile(r"[A-Za-z_]", re.ASCII)
_IDENTIFIER_CONTINUE = re.compile(r"[A-Za-z0-9_]", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_SAFE_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z", re.ASCII)
TERMINAL_MESSAGE_SIDECAR_FILENAME = "terminal-message.json"


class TerminalMessageError(ValueError):
    """Safe, value-free error raised while validating or rendering a message."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Workflow terminal message is unavailable.")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<{self.code}>)"


@dataclass(frozen=True, slots=True, repr=False)
class TerminalMessageDefinition:
    template: str = field(repr=False)
    bindings: dict[str, dict[str, str]] = field(repr=False)


def validate_terminal_message_settings(value: object) -> TerminalMessageDefinition:
    """Validate the namespaced metadata value without rewriting its source YAML."""
    if type(value) is not dict or set(value) != {"version", "template", "bindings"}:
        raise TerminalMessageError("invalid_definition")
    if type(value["version"]) is not int or value["version"] != 1:
        raise TerminalMessageError("invalid_version")

    template = value["template"]
    _validate_text(template, error_code="value_too_large")
    try:
        parsed_template = parse_prompt_template(template)
        validated_bindings = validate_prompt_bindings(
            value["bindings"], parsed_template.placeholder_names
        )
    except AgentPromptError as error:
        raise TerminalMessageError(error.code) from None
    except Exception:
        raise TerminalMessageError("invalid_definition") from None
    if not template.strip():
        raise TerminalMessageError("empty_template")

    raw_bindings = value["bindings"]
    assert type(raw_bindings) is dict
    for name, binding in validated_bindings.items():
        _validate_text(binding.from_expression, error_code="value_too_large")
        expression = binding.from_expression[2:-1].strip()
        if _unsafe_jq_expression(expression):
            raise TerminalMessageError("invalid_expression")
        try:
            compile_static_jq_expression(expression, _VARIABLE_NAMES)
        except Exception:
            raise TerminalMessageError("invalid_expression") from None
        raw_binding = raw_bindings[name]
        assert type(raw_binding) is dict
        raw_format = raw_binding["format"]
        if type(raw_format) is not str:
            raise TerminalMessageError("invalid_format")
        _validate_text(raw_format, error_code="value_too_large")

    return TerminalMessageDefinition(
        template=template,
        bindings={
            name: {"from": binding.from_expression, "format": binding.format}
            for name, binding in validated_bindings.items()
        },
    )


def terminal_message_settings_from_definition(
    definition: object,
) -> TerminalMessageDefinition | None:
    """Read and validate the optional OWS document metadata extension."""
    if type(definition) is not dict:
        return None
    document = definition.get("document")
    if type(document) is not dict:
        return None
    metadata = document.get("metadata")
    if type(metadata) is not dict or TERMINAL_MESSAGE_METADATA_KEY not in metadata:
        return None
    return validate_terminal_message_settings(metadata[TERMINAL_MESSAGE_METADATA_KEY])


def terminal_message_context(
    *,
    normalized_input: dict[str, Any],
    result: dict[str, Any],
    business_status: str | None,
    workflow_id: str,
    run_id: str,
) -> dict[str, Any]:
    """Build the only variables exposed to terminal-message jq expressions."""
    return {
        "input": normalized_input,
        "result": result,
        "business_status": business_status,
        "workflow_id": workflow_id,
        "run_id": run_id,
    }


def build_terminal_message_sidecar(
    identity: Mapping[str, Any],
    message: str,
    *,
    reason_code: str | None = None,
) -> dict[str, Any]:
    """Create a bounded, digest-bound run terminal-message record."""
    normalized_identity = _validated_sidecar_identity(identity)
    _validate_text(message, error_code="message_too_large")
    if not message.strip():
        raise TerminalMessageError("empty_message")
    if reason_code is not None and (
        type(reason_code) is not str or _SAFE_REASON_CODE.fullmatch(reason_code) is None
    ):
        raise TerminalMessageError("invalid_reason_code")
    return {
        "format_version": 1,
        **normalized_identity,
        "message": message,
        "message_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
        "reason_code": reason_code,
    }


def write_terminal_message_sidecar(run_directory: Path, payload: Mapping[str, Any]) -> bool:
    """Atomically create the fixed run sidecar once; never replace an existing record."""
    try:
        if not isinstance(run_directory, Path) or not run_directory.is_dir():
            return False
        identity = {key: payload[key] for key in _SIDECAR_IDENTITY_FIELDS}
        if validate_terminal_message_sidecar(payload, identity) is None:
            return False
        destination = run_directory / TERMINAL_MESSAGE_SIDECAR_FILENAME
        if destination.exists() or destination.is_symlink():
            return False
        encoded = json.dumps(
            dict(payload),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8", errors="strict")
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".terminal-message-",
            suffix=".tmp",
            dir=run_directory,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary_path, destination)
            except FileExistsError:
                return False
            return True
        finally:
            temporary_path.unlink(missing_ok=True)
    except (OSError, TypeError, ValueError, UnicodeError, KeyError):
        return False


_SIDECAR_IDENTITY_FIELDS = (
    "workflow_id",
    "run_id",
    "definition_revision",
    "definition_digest",
    "input_digest",
)


def validate_terminal_message_sidecar(
    value: object,
    expected_identity: Mapping[str, Any],
) -> str | None:
    """Return the stored message only when the full run identity and digest match."""
    try:
        identity = _validated_sidecar_identity(expected_identity)
        required = {
            "format_version",
            *_SIDECAR_IDENTITY_FIELDS,
            "message",
            "message_sha256",
            "reason_code",
        }
        if type(value) is not dict or set(value) != required:
            return None
        if type(value.get("format_version")) is not int or value["format_version"] != 1:
            return None
        if any(value.get(key) != expected for key, expected in identity.items()):
            return None
        message = value.get("message")
        if type(message) is not str:
            return None
        _validate_text(message, error_code="message_too_large")
        if not message.strip():
            return None
        digest = hashlib.sha256(message.encode("utf-8")).hexdigest()
        if value.get("message_sha256") != digest:
            return None
        reason_code = value.get("reason_code")
        if reason_code is not None and (
            type(reason_code) is not str or _SAFE_REASON_CODE.fullmatch(reason_code) is None
        ):
            return None
        return message
    except (TerminalMessageError, TypeError, ValueError, UnicodeError):
        return None


def _validated_sidecar_identity(identity: Mapping[str, Any]) -> dict[str, Any]:
    if type(identity) is not dict or set(identity) != set(_SIDECAR_IDENTITY_FIELDS):
        raise TerminalMessageError("invalid_sidecar_identity")
    workflow_id = identity.get("workflow_id")
    run_id = identity.get("run_id")
    revision = identity.get("definition_revision")
    definition_digest = identity.get("definition_digest")
    input_digest = identity.get("input_digest")
    if (
        type(workflow_id) is not str
        or not workflow_id
        or type(run_id) is not str
        or not run_id
        or (revision is not None and (type(revision) is not int or revision < 1))
        or type(definition_digest) is not str
        or _SHA256.fullmatch(definition_digest) is None
        or type(input_digest) is not str
        or _SHA256.fullmatch(input_digest) is None
    ):
        raise TerminalMessageError("invalid_sidecar_identity")
    return {
        "workflow_id": workflow_id,
        "run_id": run_id,
        "definition_revision": revision,
        "definition_digest": definition_digest,
        "input_digest": input_digest,
    }


def render_terminal_message(
    value: object,
    context: Mapping[str, Any],
    evaluate_single_result: Callable[[str, Mapping[str, Any]], Any],
) -> str:
    """Render one terminal message using only the supplied five-value context."""
    settings = validate_terminal_message_settings(value)
    if type(context) is not dict or set(context) != _VARIABLE_NAMES:
        raise TerminalMessageError("invalid_context")
    if (
        type(context["input"]) is not dict
        or type(context["result"]) is not dict
        or (context["business_status"] is not None and type(context["business_status"]) is not str)
        or type(context["workflow_id"]) is not str
        or type(context["run_id"]) is not str
        or not callable(evaluate_single_result)
    ):
        raise TerminalMessageError("invalid_context")

    try:
        rendered = render_prompt_template(
            settings.template,
            settings.bindings,
            lambda expression: evaluate_single_result(expression, context),
            max_binding_bytes=MAX_TERMINAL_MESSAGE_BYTES,
            max_rendered_bytes=MAX_TERMINAL_MESSAGE_BYTES,
        )
    except AgentPromptError as error:
        code = {
            "binding_evaluation_failed": "evaluation_failed",
            "rendered_too_large": "message_too_large",
            "binding_too_large": "value_too_large",
        }.get(error.code, error.code)
        raise TerminalMessageError(code) from None
    except Exception:
        raise TerminalMessageError("evaluation_failed") from None

    _validate_text(rendered, error_code="message_too_large")
    if not rendered.strip():
        raise TerminalMessageError("empty_message")
    return rendered


def _validate_text(value: object, *, error_code: str) -> None:
    if type(value) is not str:
        raise TerminalMessageError("invalid_text")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise TerminalMessageError("invalid_unicode") from None
    if len(encoded) > MAX_TERMINAL_MESSAGE_BYTES:
        raise TerminalMessageError(error_code)
    if any(
        unicodedata.category(character) == "Cc" and character not in {"\t", "\n", "\r"}
        for character in value
    ):
        raise TerminalMessageError("invalid_control_character")


def _unsafe_jq_expression(expression: str) -> bool:
    if _UNSAFE_VARIABLE.search(expression) is not None:
        return True
    return bool(_disallowed_tokens(expression))


def _disallowed_tokens(expression: str) -> tuple[str, ...]:
    found: list[str] = []
    index = 0
    while index < len(expression):
        character = expression[index]
        if character == '"':
            index = _scan_string(expression, index + 1, found)
            continue
        if character == "#":
            newline = expression.find("\n", index + 1)
            index = len(expression) if newline < 0 else newline + 1
            continue
        if _IDENTIFIER_START.fullmatch(character) is not None:
            end = index + 1
            while (
                end < len(expression)
                and _IDENTIFIER_CONTINUE.fullmatch(expression[end]) is not None
            ):
                end += 1
            name = expression[index:end]
            previous = expression[index - 1] if index > 0 else ""
            if name in _DISALLOWED_JQ_TOKENS and previous not in {".", "$"}:
                found.append(name)
            index = end
            continue
        index += 1
    return tuple(found)


def _scan_string(expression: str, index: int, found: list[str]) -> int:
    while index < len(expression):
        if expression[index] == '"':
            return index + 1
        if expression[index] == "\\":
            if index + 1 < len(expression) and expression[index + 1] == "(":
                end = _interpolation_end(expression, index + 2)
                if end is None:
                    return len(expression)
                found.extend(_disallowed_tokens(expression[index + 2 : end]))
                index = end + 1
            else:
                index += 2
            continue
        index += 1
    return len(expression)


def _interpolation_end(expression: str, index: int) -> int | None:
    depth = 1
    while index < len(expression):
        character = expression[index]
        if character == '"':
            nested: list[str] = []
            index = _scan_string(expression, index + 1, nested)
            continue
        if character == "#":
            newline = expression.find("\n", index + 1)
            index = len(expression) if newline < 0 else newline + 1
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None
