"""Isolated in-memory execution of D5 structured loop plans for tests only."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

from .contracts import CompiledContract
from .interpreter import (
    OwsError,
    _escape_node_pointer_segment,
    _ScopeResult,
    _task_action,
    _WorkflowContext,
    compute_task_action,
    evaluate_jq,
    evaluate_jq_single_result,
    validate_workflow,
)

if TYPE_CHECKING:
    from .structured_loops import LoopPlan, StructuredLoopPlan


def _contains_cbvars_jq_reference(expression: str) -> bool:
    def scan(index: int, *, stop_at_closing_paren: bool = False) -> tuple[bool, int]:
        in_string = False
        escaped = False
        parenthesis_depth = 0
        while index < len(expression):
            character = expression[index]
            if in_string:
                if escaped:
                    if character == "(":
                        found, end = scan(index + 1, stop_at_closing_paren=True)
                        if found:
                            return True, end
                        index = end - 1
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    in_string = False
                index += 1
                continue
            if character == '"':
                in_string = True
            elif character == "#":
                newline = expression.find("\n", index)
                index = len(expression) if newline < 0 else newline
            elif character == "(":
                parenthesis_depth += 1
            elif character == ")":
                if stop_at_closing_paren and parenthesis_depth == 0:
                    return False, index + 1
                if parenthesis_depth:
                    parenthesis_depth -= 1
            elif expression.startswith("$cbvars", index):
                end = index + len("$cbvars")
                if end == len(expression) or not (
                    expression[end].isalnum() or expression[end] == "_"
                ):
                    return True, end
                index = end - 1
            index += 1
        return False, index

    found, _ = scan(0)
    return found


class _StructuredLoopControlSignal(Exception):
    """Internal control transfer consumed only by the matching loop runtime."""

    def __init__(self, operation: str, target_loop_pointer: str, input_data: Any) -> None:
        self.operation = operation
        self.target_loop_pointer = target_loop_pointer
        self.input_data = input_data
        super().__init__(operation)


class _PureD5PlanExecutor:
    """Test-only in-memory D5 executor; production Workflow entrypoints never use it."""

    def __init__(
        self,
        definition: dict[str, Any],
        *,
        strict_contract: CompiledContract,
        max_tasks: int,
    ) -> None:
        from .structured_loops import (
            LOOP_CONTROL_TARGET,
            LOOP_MARKER_KEY,
            compile_structured_loop_plan,
        )

        if max_tasks < 1:
            raise ValueError("max_tasks must be positive")
        self.definition = deepcopy(definition)
        self.strict_contract = strict_contract
        self.max_tasks = max_tasks
        self.task_count = 0
        for task_spec in self._task_specs(self.definition.get("do")):
            target = task_spec.get("call")
            if target is not None and target != LOOP_CONTROL_TARGET:
                raise OwsError("D5-I2 pure execution does not support non-control call tasks")
        self.plan: StructuredLoopPlan = compile_structured_loop_plan(
            self.definition,
            strict_contract=strict_contract,
        )
        if not self.plan.is_d5_revision:
            raise OwsError("D5-I2 pure execution requires an explicit D5 loop plan")
        if self.plan.agent_calls:
            raise OwsError("D5-I2 pure execution does not support Agent calls")
        if any(declaration.owner_scope != "workflow" for declaration in self.plan.declarations):
            raise OwsError("D5-I2 pure execution does not support scoped variables")
        if self._contains_cbvars_expression(self.definition):
            raise OwsError("D5-I2 pure execution does not support variable projections")

        self.loops: dict[str, LoopPlan] = {loop.node_pointer: loop for loop in self.plan.loops}
        self.controls = {control.node_pointer: control for control in self.plan.controls}
        validation_variable_names = {
            name
            for loop in self.plan.loops
            for name in (loop.each_name, loop.at_name)
            if name is not None
        }
        validation_item_name = "_d5_i2_validation_item"
        while validation_item_name in validation_variable_names:
            validation_item_name += "_"

        # Reuse the ordinary OWS and task validator after removing only the D5 syntax.
        # The original plan remains separate and is used only by this explicit test path.
        validation_definition = deepcopy(self.definition)
        self._normalize_for_validation(
            validation_definition.get("do"),
            loop_marker_key=LOOP_MARKER_KEY,
            loop_control_target=LOOP_CONTROL_TARGET,
            loops=self.loops,
            scope_node_pointer="/do",
            validation_item_name=validation_item_name,
        )
        validate_workflow(validation_definition, strict_contract=strict_contract)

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

    @staticmethod
    def _contains_cbvars_expression(value: Any) -> bool:
        if isinstance(value, str):
            if value.startswith("${") and value.endswith("}"):
                return _contains_cbvars_jq_reference(value[2:-1])
            return False
        if isinstance(value, dict):
            return any(
                _PureD5PlanExecutor._contains_cbvars_expression(child) for child in value.values()
            )
        if isinstance(value, list):
            return any(_PureD5PlanExecutor._contains_cbvars_expression(child) for child in value)
        return False

    @staticmethod
    def _normalize_for_validation(
        tasks: Any,
        *,
        loop_marker_key: str,
        loop_control_target: str,
        loops: dict[str, LoopPlan],
        scope_node_pointer: str,
        validation_item_name: str,
    ) -> None:
        if type(tasks) is not list:
            return
        for index, item in enumerate(tasks):
            if type(item) is not dict or len(item) != 1:
                continue
            task_name, task_spec = next(iter(item.items()))
            if type(task_spec) is not dict:
                continue
            node_pointer = f"{scope_node_pointer}/{index}/{_escape_node_pointer_segment(task_name)}"
            loop_plan = loops.get(node_pointer)
            metadata = task_spec.get("metadata")
            if type(metadata) is dict and loop_marker_key in metadata:
                remaining_metadata = {
                    key: value for key, value in metadata.items() if key != loop_marker_key
                }
                if remaining_metadata:
                    task_spec["metadata"] = remaining_metadata
                else:
                    task_spec.pop("metadata")
            if loop_plan is not None and loop_plan.mode in {"while", "repeat-until"}:
                task_spec["for"] = {
                    "in": "${ [0] }",
                    "each": validation_item_name,
                    "at": loop_plan.at_name,
                }
            if task_spec.get("call") == loop_control_target:
                task_spec.clear()
                task_spec["set"] = {"_d5_i2_validation_placeholder": True}
            _PureD5PlanExecutor._normalize_for_validation(
                task_spec.get("do"),
                loop_marker_key=loop_marker_key,
                loop_control_target=loop_control_target,
                loops=loops,
                scope_node_pointer=f"{node_pointer}/do",
                validation_item_name=validation_item_name,
            )

    def run(self, input_data: Any) -> Any:
        workflow_input = input_data
        input_config = self.definition.get("input", {})
        if "from" in input_config:
            workflow_input = evaluate_jq(input_config["from"], input_data)
        context = _WorkflowContext(workflow_input)
        try:
            result = self._run_scope(
                self.definition["do"],
                workflow_input,
                {},
                context,
                "do",
                "/do",
                (),
            ).value
            output_config = self.definition.get("output", {})
            if "as" in output_config:
                output_variables = {"context": context.value}
                return evaluate_jq(output_config["as"], result, output_variables)
            return result
        except _StructuredLoopControlSignal:
            raise OwsError(
                "D5-I2 pure execution received loop control outside its target loop"
            ) from None

    def _run_scope(
        self,
        tasks: list[dict[str, Any]],
        input_data: Any,
        variables: dict[str, Any],
        context: _WorkflowContext,
        scope_path: str,
        scope_node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> _ScopeResult:
        names = [next(iter(task)) for task in tasks]
        name_to_index = {name: index for index, name in enumerate(names)}
        current = input_data
        index = 0
        while index < len(tasks):
            self.task_count += 1
            if self.task_count > self.max_tasks:
                raise OwsError(f"maximum task execution count {self.max_tasks} exceeded")
            task_name, task_spec = next(iter(tasks[index].items()))
            task_path = f"{scope_path}[{index}].{task_name}"
            node_pointer = f"{scope_node_pointer}/{index}/{_escape_node_pointer_segment(task_name)}"
            loop_plan = self.loops.get(node_pointer)
            operation, _ = _task_action(task_name, task_spec)
            task_input = current
            task_input_variables = dict(variables)
            task_input_variables["context"] = context.value
            input_config = task_spec.get("input", {})
            if "from" in input_config:
                task_input = evaluate_jq(
                    input_config["from"],
                    current,
                    task_input_variables,
                )
            task_variables = dict(variables)
            task_variables["context"] = context.value
            task_variables["input"] = task_input
            action_result: Any = None

            if loop_plan is not None:
                raw_task_output = self._run_loop(
                    loop_plan,
                    task_spec,
                    task_input,
                    task_variables,
                    context,
                    task_path,
                    iteration_vector,
                )
            elif operation == "do":
                nested = self._run_scope(
                    task_spec["do"],
                    task_input,
                    dict(variables),
                    context,
                    f"{task_path}.do",
                    f"{node_pointer}/do",
                    iteration_vector,
                )
                raw_task_output = nested.value
            elif operation == "call":
                control = self.controls.get(node_pointer)
                if control is None:
                    raise OwsError(
                        f"D5-I2 pure execution encountered unplanned loop control at {node_pointer}"
                    )
                raise _StructuredLoopControlSignal(
                    control.operation,
                    control.target_loop_pointer,
                    task_input,
                )
            else:
                action_result = compute_task_action(
                    operation,
                    task_spec,
                    task_input,
                    task_variables,
                )
                raw_task_output = task_input if operation == "switch" else action_result

            output_config = task_spec.get("output", {})
            if "as" in output_config:
                output_variables = dict(variables)
                output_variables.update({"context": context.value, "input": task_input})
                transformed_output = evaluate_jq(
                    output_config["as"],
                    raw_task_output,
                    output_variables,
                )
            else:
                transformed_output = raw_task_output

            export_config = task_spec.get("export", {})
            if "as" in export_config:
                export_variables = dict(variables)
                export_variables.update(
                    {
                        "context": context.value,
                        "input": task_input,
                        "output": transformed_output,
                    }
                )
                context.value = evaluate_jq(
                    export_config["as"],
                    transformed_output,
                    export_variables,
                )

            current = transformed_output
            if operation == "switch":
                directive = action_result["__ows_control__"]
            else:
                directive = task_spec.get("then", "continue")
            if directive == "exit":
                return _ScopeResult(current, exited=True)
            if directive == "continue":
                index += 1
            else:
                index = name_to_index[directive]
        return _ScopeResult(current)

    def _run_loop(
        self,
        loop: LoopPlan,
        task_spec: dict[str, Any],
        task_input: Any,
        task_variables: dict[str, Any],
        context: _WorkflowContext,
        task_path: str,
        iteration_vector: tuple[int, ...],
    ) -> Any:
        loop_pointer = loop.node_pointer
        body_pointer = f"{loop_pointer}/do"
        if loop.mode == "for":
            collection = compute_task_action("for", task_spec, task_input, task_variables)
            each_name = loop.each_name
            at_name = loop.at_name
            if each_name is None:
                raise OwsError("D5-I2 pure execution received an incomplete For plan")
            outputs: list[Any] = []
            for index, item in enumerate(collection):
                body_variables = dict(task_variables)
                body_variables[each_name] = item
                body_variables[at_name] = index
                try:
                    body_result = self._run_scope(
                        task_spec["do"],
                        task_input,
                        body_variables,
                        context,
                        f"{task_path}.iteration[{index}].do",
                        body_pointer,
                        iteration_vector + (index,),
                    )
                except _StructuredLoopControlSignal as signal:
                    if signal.target_loop_pointer != loop_pointer:
                        raise OwsError(
                            "D5-I2 pure execution received a loop control target mismatch"
                        ) from None
                    outputs.append(signal.input_data)
                    if signal.operation == "break":
                        break
                    if signal.operation != "continue":
                        raise OwsError(
                            "D5-I2 pure execution received an unknown loop control"
                        ) from None
                else:
                    outputs.append(body_result.value)
            return outputs

        if loop.condition is None or loop.at_name is None:
            raise OwsError("D5-I2 pure execution received an incomplete conditional loop plan")
        maximum = self._resolve_max_iterations(loop.max_iterations, task_input, task_variables)
        if loop.mode == "while":
            return self._run_while(
                loop,
                task_spec,
                task_input,
                task_variables,
                context,
                task_path,
                iteration_vector,
                maximum,
            )
        if loop.mode == "repeat-until":
            return self._run_repeat_until(
                loop,
                task_spec,
                task_input,
                task_variables,
                context,
                task_path,
                iteration_vector,
                maximum,
            )
        raise OwsError("D5-I2 pure execution received an unsupported loop mode")

    @staticmethod
    def _resolve_max_iterations(
        value: int | str | None, input_data: Any, variables: dict[str, Any]
    ) -> int:
        if type(value) is int:
            maximum = value
        elif isinstance(value, str):
            try:
                maximum = evaluate_jq_single_result(value, input_data, variables)
            except OwsError:
                raise OwsError(
                    "structured loop max_iterations must produce exactly one positive integer"
                ) from None
        else:
            raise OwsError("structured loop max_iterations is invalid")
        if type(maximum) is not int or maximum <= 0:
            raise OwsError("structured loop max_iterations must be a positive integer")
        return maximum

    @staticmethod
    def _evaluate_condition(
        expression: str,
        input_data: Any,
        variables: dict[str, Any],
    ) -> bool:
        try:
            condition = evaluate_jq_single_result(expression, input_data, variables)
        except OwsError:
            raise OwsError("structured loop condition must produce exactly one boolean") from None
        if type(condition) is not bool:
            raise OwsError("structured loop condition must produce exactly one boolean")
        return condition

    def _run_while(
        self,
        loop: LoopPlan,
        task_spec: dict[str, Any],
        task_input: Any,
        variables: dict[str, Any],
        context: _WorkflowContext,
        task_path: str,
        iteration_vector: tuple[int, ...],
        maximum: int,
    ) -> dict[str, Any]:
        last: Any = None
        iterations = 0
        condition_input = task_input
        while True:
            condition_variables = dict(variables)
            condition_variables.update(
                {"context": context.value, "input": task_input, loop.at_name: iterations}
            )
            if not self._evaluate_condition(
                loop.condition or "", condition_input, condition_variables
            ):
                termination = "condition"
                break
            if iterations >= maximum:
                termination = "limit"
                break
            body_variables = dict(variables)
            body_variables[loop.at_name or "index"] = iterations
            try:
                body_result = self._run_scope(
                    task_spec["do"],
                    task_input,
                    body_variables,
                    context,
                    f"{task_path}.iteration[{iterations}].do",
                    f"{loop.node_pointer}/do",
                    iteration_vector + (iterations,),
                )
            except _StructuredLoopControlSignal as signal:
                self._check_control_target(signal, loop)
                last = signal.input_data
                iterations += 1
                if signal.operation == "break":
                    termination = "break"
                    break
                if signal.operation != "continue":
                    raise OwsError(
                        "D5-I2 pure execution received an unknown loop control"
                    ) from None
            else:
                last = body_result.value
                iterations += 1
            condition_input = last
        return {"iterations": iterations, "termination": termination, "last": last}

    def _run_repeat_until(
        self,
        loop: LoopPlan,
        task_spec: dict[str, Any],
        task_input: Any,
        variables: dict[str, Any],
        context: _WorkflowContext,
        task_path: str,
        iteration_vector: tuple[int, ...],
        maximum: int,
    ) -> dict[str, Any]:
        last: Any = None
        iterations = 0
        while True:
            completed_index = iterations
            body_variables = dict(variables)
            body_variables[loop.at_name or "index"] = completed_index
            try:
                body_result = self._run_scope(
                    task_spec["do"],
                    task_input,
                    body_variables,
                    context,
                    f"{task_path}.iteration[{completed_index}].do",
                    f"{loop.node_pointer}/do",
                    iteration_vector + (completed_index,),
                )
            except _StructuredLoopControlSignal as signal:
                self._check_control_target(signal, loop)
                last = signal.input_data
                iterations += 1
                if signal.operation == "break":
                    termination = "break"
                    break
                if signal.operation != "continue":
                    raise OwsError(
                        "D5-I2 pure execution received an unknown loop control"
                    ) from None
            else:
                last = body_result.value
                iterations += 1

            condition_variables = dict(variables)
            condition_variables.update(
                {
                    "context": context.value,
                    "input": task_input,
                    loop.at_name or "index": completed_index,
                }
            )
            if self._evaluate_condition(loop.condition or "", last, condition_variables):
                termination = "condition"
                break
            if iterations >= maximum:
                termination = "limit"
                break
        return {"iterations": iterations, "termination": termination, "last": last}

    @staticmethod
    def _check_control_target(
        signal: _StructuredLoopControlSignal,
        loop: LoopPlan,
    ) -> None:
        if signal.target_loop_pointer != loop.node_pointer:
            raise OwsError("D5-I2 pure execution received a loop control target mismatch") from None


def execute_structured_loop_plan_for_tests(
    definition: dict[str, Any],
    input_data: Any,
    *,
    strict_contract: CompiledContract,
    max_tasks: int = 10_000,
) -> Any:
    """Run the isolated pure D5 plan used by tests; no service/runtime calls are wired here."""
    return _PureD5PlanExecutor(
        definition,
        strict_contract=strict_contract,
        max_tasks=max_tasks,
    ).run(input_data)
