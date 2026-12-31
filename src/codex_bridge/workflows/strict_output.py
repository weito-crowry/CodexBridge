from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .contracts import (
    CompiledContract,
    ContractOutputInvalid,
    canonical_json,
    sha256_json,
    validate_output,
)
from .derived_execution import DerivedExecutionError, validate_derived_execution

_DERIVED_RESULT_FIELDS = frozenset({"partial", "mode", "source_run_id", "plan_digest", "output"})


class DerivedOutputBindingMismatch(ValueError):
    """The derived result wrapper does not match its verified saved execution plan."""


def validate_strict_workflow_output(
    result: object,
    *,
    contract: CompiledContract,
    definition: Mapping[str, Any],
    derived_execution: object | None,
    derived_execution_sha256: str | None,
) -> dict[str, Any]:
    """Validate ordinary results or a plan-bound partial derived result wrapper."""
    if derived_execution_sha256 is None:
        if derived_execution is not None:
            raise DerivedOutputBindingMismatch() from None
        return validate_output(contract, result)
    if derived_execution is None or type(derived_execution_sha256) is not str:
        raise DerivedOutputBindingMismatch() from None
    try:
        execution = validate_derived_execution(derived_execution)
        if sha256_json(execution) != derived_execution_sha256:
            raise DerivedOutputBindingMismatch() from None
    except DerivedExecutionError:
        raise DerivedOutputBindingMismatch() from None
    if type(execution) is not dict:
        raise DerivedOutputBindingMismatch() from None
    source = execution.get("source")
    if type(source) is not dict:
        raise DerivedOutputBindingMismatch() from None
    if (
        type(result) is not dict
        or set(result) != _DERIVED_RESULT_FIELDS
        or result.get("partial") is not True
        or result.get("mode") != execution.get("mode")
        or result.get("source_run_id") != source.get("run_id")
        or result.get("plan_digest") != execution.get("plan_digest")
        or "output" not in result
    ):
        raise DerivedOutputBindingMismatch() from None

    output_value = result["output"]
    try:
        canonical_json(output_value)
    except Exception:
        raise ContractOutputInvalid() from None
    if _reaches_definition_output_boundary(execution, definition):
        validated_output = validate_output(contract, output_value)
    else:
        validated_output = copy.deepcopy(output_value)
    return {
        "partial": True,
        "mode": execution["mode"],
        "source_run_id": source["run_id"],
        "plan_digest": execution["plan_digest"],
        "output": validated_output,
    }


def _reaches_definition_output_boundary(
    execution: Mapping[str, Any], definition: Mapping[str, Any]
) -> bool:
    output_config = definition.get("output")
    if isinstance(output_config, dict) and "as" in output_config:
        # Derived interpreter execution returns at the selected task boundary and does
        # not evaluate the definition-level output expression.
        return False
    plan = execution.get("plan")
    items = plan.get("items") if isinstance(plan, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[-1], dict):
        return False
    item = items[-1]
    identity = item.get("identity")
    control = item.get("control")
    next_position = control.get("next_position") if isinstance(control, dict) else None
    return (
        isinstance(identity, dict)
        and identity.get("scope") == "do"
        and identity.get("iteration_vector") == []
        and isinstance(next_position, dict)
        and next_position.get("scope_node_pointer") == "/do"
        and next_position.get("node_pointer") is None
        and next_position.get("task_index") is None
        and next_position.get("scope_terminal") is True
    )
