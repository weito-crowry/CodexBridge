"""Pure re-analysis of an Agent result already stored in its run ledger."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .agent_contracts import (
    AgentResult,
    PreparedProviderRequest,
    _parse_agent_json_response,
    _validate_agent_json_value,
)
from .contracts import ContractOutputInvalid, ContractResourceLimit, canonical_json

_FENCED_JSON = re.compile(r"\A\s*```(?:json)?[ \t]*\r?\n.*\r?\n```\s*\Z", re.DOTALL)


@dataclass(frozen=True, slots=True, repr=False)
class AgentSavedTextReparse:
    invocation_id: str = field(repr=False)
    status: str = field(repr=False)
    reason_code: str = field(repr=False)
    response_format: str | None = field(repr=False)
    parse_kind: str | None = field(repr=False)
    stored_result_matches: bool | None = field(repr=False)

    def __repr__(self) -> str:
        return f"AgentSavedTextReparse(status={self.status!r}, reason_code={self.reason_code!r})"


def reparse_saved_agent_text(record: Any) -> AgentSavedTextReparse:
    """Reparse canonical ledger text against its stored request contract only."""
    invocation_id = getattr(record, "invocation_id", "")
    if type(invocation_id) is not str or not invocation_id:
        return AgentSavedTextReparse("", "unavailable", "agent_record_invalid", None, None, None)
    try:
        prepared = record.request
        if not isinstance(prepared, PreparedProviderRequest):
            raise ValueError
        if record.result_json is None or record.result_sha256 is None:
            reason = (
                "agent_maybe_sent_result_missing"
                if record.dispatch_state == "MAYBE_SENT"
                else "agent_saved_result_missing"
            )
            return AgentSavedTextReparse(
                invocation_id, "missing", reason, _response_format(prepared), None, None
            )
        saved = AgentResult.from_json(record.result_json)
        if saved.invocation_id != invocation_id:
            raise ValueError
        final_text = saved.final_text
        response = prepared.response
        response_format = _response_format(prepared)
        if final_text is None:
            return AgentSavedTextReparse(
                invocation_id,
                "missing",
                "agent_saved_final_text_missing",
                response_format,
                None,
                None,
            )
        if response_format != "json":
            matches = (
                saved.status == "SUCCEEDED"
                and saved.final_text == final_text
                and saved.data is None
            )
            return AgentSavedTextReparse(
                invocation_id,
                "verified" if matches else "mismatch",
                "agent_saved_text_matches" if matches else "agent_saved_result_mismatch",
                response_format,
                "text",
                matches,
            )
        if type(response) is not dict:
            return AgentSavedTextReparse(
                invocation_id,
                "unsupported",
                "agent_saved_response_contract_unavailable",
                response_format,
                None,
                None,
            )
        try:
            parsed = _parse_agent_json_response(final_text)
        except (ContractResourceLimit, RecursionError):
            return AgentSavedTextReparse(
                invocation_id,
                "unsupported",
                "agent_saved_text_resource_limit",
                response_format,
                "invalid_json",
                None,
            )
        except Exception:
            return AgentSavedTextReparse(
                invocation_id,
                "mismatch",
                "agent_saved_text_invalid_json",
                response_format,
                "invalid_json",
                False,
            )
        try:
            if "schema" in response:
                parsed, _removed = _validate_agent_json_value(response["schema"], parsed)
        except ContractResourceLimit:
            return AgentSavedTextReparse(
                invocation_id,
                "unsupported",
                "agent_saved_text_resource_limit",
                response_format,
                _parse_kind(final_text),
                None,
            )
        except ContractOutputInvalid:
            return AgentSavedTextReparse(
                invocation_id,
                "mismatch",
                "agent_saved_text_contract_mismatch",
                response_format,
                _parse_kind(final_text),
                False,
            )
        except Exception:
            return AgentSavedTextReparse(
                invocation_id,
                "unsupported",
                "agent_saved_response_contract_unsupported",
                response_format,
                _parse_kind(final_text),
                None,
            )
        matches = saved.status == "SUCCEEDED" and _same_json(saved.data, parsed)
        return AgentSavedTextReparse(
            invocation_id,
            "verified" if matches else "mismatch",
            "agent_saved_result_matches_reparse"
            if matches
            else "agent_saved_result_reparse_differs",
            response_format,
            _parse_kind(final_text),
            matches,
        )
    except Exception:
        return AgentSavedTextReparse(
            invocation_id, "unavailable", "agent_saved_result_unavailable", None, None, None
        )


def _response_format(prepared: PreparedProviderRequest) -> str | None:
    response = prepared.response
    if type(response) is not dict:
        return None
    value = response.get("format")
    return value if type(value) is str else None


def _parse_kind(final_text: str) -> str:
    return "fenced_json" if _FENCED_JSON.fullmatch(final_text) is not None else "json"


def _same_json(left: Any, right: Any) -> bool:
    try:
        return canonical_json(left) == canonical_json(right)
    except Exception:
        return False


__all__ = ["AgentSavedTextReparse", "reparse_saved_agent_text"]
