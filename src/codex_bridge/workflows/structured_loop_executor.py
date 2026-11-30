"""Isolated pure D5 test entry routed through the production Interpreter core."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

from .contracts import CompiledContract
from .interpreter import Interpreter, OwsError

if TYPE_CHECKING:
    from .structured_loops import StructuredLoopPlan


def _contains_cbvars_jq_reference(expression: str) -> bool:
    index = 0
    in_string = False
    escaped = False
    while index < len(expression):
        character = expression[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        elif character == '"':
            in_string = True
        elif character == "#":
            newline = expression.find("\n", index)
            index = len(expression) if newline < 0 else newline
        elif expression.startswith("$cbvars", index):
            end = index + len("$cbvars")
            if end == len(expression) or not (expression[end].isalnum() or expression[end] == "_"):
                return True
            index = end - 1
        index += 1
    return False


def _contains_cbvars_expression(value: Any) -> bool:
    if isinstance(value, str):
        return (
            value.startswith("${")
            and value.endswith("}")
            and _contains_cbvars_jq_reference(value[2:-1])
        )
    if isinstance(value, dict):
        return any(_contains_cbvars_expression(child) for child in value.values())
    if isinstance(value, list):
        return any(_contains_cbvars_expression(child) for child in value)
    return False


class _PureD5PlanExecutor:
    """Keep I2's no-call/no-scope test boundary while sharing Interpreter control flow."""

    def __init__(
        self,
        definition: dict[str, Any],
        *,
        strict_contract: CompiledContract,
        max_tasks: int,
    ) -> None:
        from .structured_loops import (
            LOOP_CONTROL_TARGET,
            StructuredLoopError,
            compile_structured_loop_plan,
        )

        self.definition = deepcopy(definition)
        self.strict_contract = strict_contract
        self.max_tasks = max_tasks
        try:
            self.plan: StructuredLoopPlan = compile_structured_loop_plan(
                self.definition,
                strict_contract=strict_contract,
            )
        except StructuredLoopError:
            raise OwsError("D5-I2 pure execution rejected an invalid loop plan") from None
        if not self.plan.is_d5_revision:
            raise OwsError("D5-I2 pure execution requires an explicit D5 loop plan")
        for task_spec in self._task_specs(self.definition.get("do")):
            target = task_spec.get("call")
            if target is not None and target != LOOP_CONTROL_TARGET:
                raise OwsError("D5-I2 pure execution does not support non-control call tasks")
        if self.plan.agent_calls:
            raise OwsError("D5-I2 pure execution does not support Agent calls")
        if any(declaration.owner_scope != "workflow" for declaration in self.plan.declarations):
            raise OwsError("D5-I2 pure execution does not support scoped variables")
        if _contains_cbvars_expression(self.definition):
            raise OwsError("D5-I2 pure execution does not support variable projections")

    @staticmethod
    def _task_specs(tasks: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if type(tasks) is not list:
            return result
        for item in tasks:
            if type(item) is not dict or len(item) != 1:
                continue
            spec = next(iter(item.values()))
            if type(spec) is not dict:
                continue
            result.append(spec)
            result.extend(_PureD5PlanExecutor._task_specs(spec.get("do")))
        return result

    def run(self, input_data: Any) -> Any:
        return Interpreter(
            self.definition,
            max_tasks=self.max_tasks,
            _structured_loop_plan=self.plan,
            _strict_contract_override=self.strict_contract,
        ).run(input_data)


def execute_structured_loop_plan_for_tests(
    definition: dict[str, Any],
    input_data: Any,
    *,
    strict_contract: CompiledContract,
    max_tasks: int = 10_000,
) -> Any:
    """Run I2 pure D5 fixtures through the shared Interpreter execution path."""
    return _PureD5PlanExecutor(
        definition,
        strict_contract=strict_contract,
        max_tasks=max_tasks,
    ).run(input_data)
