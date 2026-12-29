"""Read-only planning for a bounded Workflow debug preview."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .contracts import canonical_json, sha256_json
from .data_inspector import DataInspector, InspectionTarget
from .debug_pins import DebugPins, InvalidPin
from .debug_profiles import DebugProfileStore
from .execution_checkpoints import (
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointRecord,
    NodeInvocationIdentity,
)
from .recovery_analyzer import RecoveryAnalysis, RecoveryAnalyzer
from .strict_definitions import StrictDefinitionRevision, StrictWorkflowDefinitionStore

Json = dict[str, Any]
_PAGE_SIZE = 1000
_MAX_PREVIEW_ITEMS = 1000
_STATEFUL_CONTROL_KINDS = frozenset({"switch", "for", "do", "codexbridge-workflow"})


class ExecutionPlanError(ValueError):
    """A preview request does not identify one exact saved execution plan."""


class WorkflowExecutionPlanner:
    """Resolve saved identities and fixture inputs without dispatching Workflow work."""

    def __init__(
        self,
        state_root: Path,
        inspector: DataInspector,
        profiles: DebugProfileStore,
        pins: DebugPins,
        allowed_roots: tuple[str, ...],
    ) -> None:
        self._definitions = StrictWorkflowDefinitionStore(state_root)
        self._inspector = inspector
        self._profiles = profiles
        self._pins = pins
        self._recovery = RecoveryAnalyzer(state_root, allowed_roots)

    def preview(
        self,
        target: InspectionTarget,
        *,
        profile_id: str,
        profile_revision: int,
        mode: str,
        invocation: NodeInvocationIdentity,
        explicit_inputs: list[Json] | None = None,
    ) -> Json:
        if mode not in {"single", "to", "from", "resume"}:
            raise ExecutionPlanError()
        if type(profile_revision) is not int or profile_revision < 1:
            raise ExecutionPlanError()
        if type(profile_id) is not str or not profile_id.strip() or len(profile_id) > 128:
            raise ExecutionPlanError()

        root_target = InspectionTarget(
            target.run_id, target.workflow_id, target.request_digest, target.run_id
        )
        root_binding = self._inspector.binding(root_target)
        root = self._definitions.get_d6_exact(
            root_binding.definition_id, root_binding.definition_revision
        )
        profile = self._profiles.get(root.definition_id, profile_id, profile_revision)
        profile_data = profile.data
        if (
            profile_data.get("definition_id") != root.definition_id
            or profile_data.get("definition_revision") != root.revision
            or profile_data.get("binding_digest") != root.binding_digest
            or root_binding.definition_id != root.definition_id
            or root_binding.definition_revision != root.revision
            or root_binding.binding_digest != root.binding_digest
        ):
            raise ExecutionCheckpointBindingMismatch()

        execution_binding = self._inspector.binding(target)
        identities = self._all_invocations(target)
        try:
            selected_index = identities.index(invocation)
        except ValueError:
            # Use the exact reader for its established missing-versus-binding result.
            self._inspector.inspect(target, invocation)
            raise ExecutionPlanError() from None

        identity_data = self._inspector.inspect_records(target, invocation)
        selected_post = identity_data[2]
        selected_address = self._pins.address(identity_data[0].pre.source, root)
        selected_owner, _, _ = self._pins.resolve_address(root, selected_address)
        if (
            selected_owner.definition_id != execution_binding.definition_id
            or selected_owner.revision != execution_binding.definition_revision
        ):
            raise ExecutionCheckpointBindingMismatch()

        pins = profile_data.get("pins")
        if type(pins) is not dict:
            raise ExecutionPlanError()
        indices, resume_start, resume_issue = self._select_indices(
            mode,
            identities,
            selected_index,
            selected_post,
            selected_address,
            root,
            target,
        )
        truncated = len(indices) > _MAX_PREVIEW_ITEMS
        indices = indices[:_MAX_PREVIEW_ITEMS]
        explicit_by_address = self._explicit_inputs(
            [] if explicit_inputs is None else explicit_inputs,
            root,
            target,
            identities,
            indices,
        )

        unresolved: list[Json] = []
        if resume_issue is not None:
            unresolved.append(resume_issue)
        if truncated:
            unresolved.append({"reason": "preview_item_limit", "retryable": False})

        records: dict[NodeInvocationIdentity, tuple[Any, Any, Any]] = {invocation: identity_data}
        item_values: dict[NodeInvocationIdentity, Json] = {}
        dynamic_frontier: Json | None = None
        recovery_analysis: RecoveryAnalysis | None = None
        recovery_analysis_attempted = False

        def analyze_recovery() -> RecoveryAnalysis | None:
            nonlocal recovery_analysis, recovery_analysis_attempted
            if not recovery_analysis_attempted:
                recovery_analysis_attempted = True
                try:
                    recovery_analysis = self._recovery.analyze(
                        target.run_id,
                        expected_workflow_id=target.workflow_id,
                        expected_request_digest=target.request_digest,
                    )
                except Exception:
                    recovery_analysis = None
            return recovery_analysis

        def record_for(identity: NodeInvocationIdentity) -> tuple[Any, Any, Any]:
            cached = records.get(identity)
            if cached is not None:
                return cached
            value = self._inspector.inspect_records(target, identity)
            records[identity] = value
            return value

        def address_for(identity: NodeInvocationIdentity) -> tuple[Json, Json, Json]:
            inspected, _, _ = record_for(identity)
            pre_address = self._pins.address(inspected.pre.source, root)
            post_address = {**pre_address, "kind": "POST"}
            return pre_address, post_address, inspected

        for position, list_index in enumerate(indices, start=1):
            identity = identities[list_index]
            pre_address, post_address, _ = address_for(identity)
            pre_key = sha256_json(pre_address)
            post_key = sha256_json(post_address)
            raw_pre_pin = pins.get(pre_key)
            raw_post_pin = pins.get(post_key)
            pre_pin = (
                self._pins.validate_pin(root, raw_pre_pin) if raw_pre_pin is not None else None
            )
            post_pin = (
                self._pins.validate_pin(root, raw_post_pin) if raw_post_pin is not None else None
            )
            explicit = explicit_by_address.get(sha256_json(pre_address))
            _, pre_record, post_record = record_for(identity)
            owner, task, _ = self._pins.resolve_address(root, pre_address)
            if (
                owner.definition_id != identity.definition_id
                or owner.revision != identity.definition_revision
            ):
                raise ExecutionCheckpointBindingMismatch()

            input_resolution = self._input_resolution(
                explicit,
                pre_pin,
                pre_record,
                task,
                identity,
                list_index,
                identities,
                item_values,
                pins,
                root,
                record_for,
                address_for,
                analyze_recovery,
            )
            control = self._control_summary(
                identity,
                post_record,
                root,
                pre_address,
            )
            task_kind = _task_kind(task)
            saved_input = pre_record.effective_input
            input_known = (
                input_resolution["source"] in {"explicit", "PIN", "inherited"}
                and input_resolution.get("status") == "planned"
                and type(input_resolution.get("present")) is bool
            )
            saved_present = saved_input is not None and saved_input.present
            input_changed = input_known and (
                saved_present != input_resolution["present"]
                or (
                    saved_present
                    and canonical_json(input_resolution.get("value"))
                    != canonical_json(saved_input.value)
                )
            )
            output_changed = post_pin is not None and (
                post_record is None
                or post_record.effective_output is None
                or not post_record.effective_output.present
                or canonical_json(post_pin["value"])
                != canonical_json(post_record.effective_output.value)
            )
            output_resolution, action, action_reason, state_evidence = self._output_resolution(
                post_pin, post_record, task, control, identity, analyze_recovery
            )

            new_frontier: Json | None = None
            if task.get("call") is not None and post_pin is None:
                evidence = _post_evidence(post_record, task, control, identity, analyze_recovery)
                if post_record is None:
                    action = "unresolved"
                    action_reason = "side_effect_state_unknown"
                elif input_changed:
                    action = "unresolved"
                    action_reason = "completed_side_effect_input_changed"
                    output_resolution = {
                        "source": "checkpoint",
                        "present": True,
                        "value": post_record.effective_output.value,
                        "status": "unresolved",
                    }
                    state_evidence = evidence
                elif not input_known:
                    action = "unresolved"
                    action_reason = "completed_side_effect_input_unresolved"
                    output_resolution = {
                        "source": "checkpoint",
                        "present": True,
                        "value": post_record.effective_output.value,
                        "origin": post_record.output_origin,
                        "status": "unresolved",
                    }
                    state_evidence = evidence
                elif not evidence["sufficient"]:
                    action = "unresolved"
                    action_reason = "completed_side_effect_state_evidence_missing"
                    output_resolution = {
                        "source": "checkpoint",
                        "present": post_record.effective_output.present
                        if post_record.effective_output is not None
                        else False,
                        **(
                            {"value": post_record.effective_output.value}
                            if post_record.effective_output is not None
                            and post_record.effective_output.present
                            else {}
                        ),
                        "status": "unresolved",
                    }
                    state_evidence = evidence
                else:
                    action = "reuse"
                    action_reason = None
                    output_resolution = {
                        "source": "checkpoint",
                        "present": True,
                        "value": post_record.effective_output.value,
                        "origin": post_record.output_origin,
                        "status": "reused",
                    }
                    state_evidence = evidence
            if input_changed or output_changed:
                new_frontier = {
                    "position": position,
                    "node_pointer": identity.node_pointer,
                    "scope": identity.scope,
                    "iteration_vector": list(identity.iteration_vector),
                    "reason": (
                        "control_input_overridden"
                        if task_kind in _STATEFUL_CONTROL_KINDS
                        else "upstream_value_overridden"
                    ),
                }
            if task_kind in _STATEFUL_CONTROL_KINDS and (input_changed or output_changed):
                control["status"] = "dynamic"
                control["reason"] = "control_input_overridden"
            if (
                task_kind in _STATEFUL_CONTROL_KINDS
                and post_record is None
                and (mode in {"from", "resume"} or list_index < selected_index)
            ):
                new_frontier = {
                    "position": position,
                    "node_pointer": identity.node_pointer,
                    "scope": identity.scope,
                    "iteration_vector": list(identity.iteration_vector),
                    "reason": "control_state_unknown",
                }

            reachability = "observed"
            if dynamic_frontier is not None and dynamic_frontier["position"] < position:
                reachability = "dynamic"
            item: Json = {
                "position": position,
                "sequence": list_index + 1,
                "identity": _identity_json(identity),
                "address": pre_address,
                "scope": identity.scope,
                "call_path": pre_address["calls"],
                "iteration_vector": list(identity.iteration_vector),
                "task_kind": task_kind,
                "input": input_resolution,
                "action": action,
                "reachability": reachability,
                "control": control,
            }
            if action_reason is not None:
                item["reason"] = action_reason
                unresolved.append(
                    {
                        "position": position,
                        "node_pointer": identity.node_pointer,
                        "reason": action_reason,
                        "retryable": False,
                    }
                )
            if output_resolution is not None:
                item["output"] = output_resolution
            if state_evidence is not None:
                item["state_evidence"] = state_evidence
            if input_resolution.get("status") == "unresolved":
                unresolved.append(
                    {
                        "position": position,
                        "node_pointer": identity.node_pointer,
                        "reason": input_resolution.get("reason", "input_unresolved"),
                        "retryable": False,
                    }
                )
            item_values[identity] = {
                "input_source": input_resolution["source"],
                "input_value": input_resolution.get("value"),
                "input_present": input_resolution.get("present", False),
                "input_changed": input_changed,
                "output_changed": output_changed,
                "output": output_resolution,
                "action": action,
            }
            if control.get("status") == "invalid":
                unresolved.append(
                    {
                        "position": position,
                        "node_pointer": identity.node_pointer,
                        "reason": "control_state_unverified",
                        "retryable": False,
                    }
                )
            item_values[identity]["item"] = item
            if new_frontier is not None:
                dynamic_frontier = _earlier_frontier(dynamic_frontier, new_frontier)

        # Check recorded control edges against the next PRE in the same call path,
        # scope, and iteration. PRE storage order is used only after this identity
        # context has been retained in each item.
        for position, list_index in enumerate(indices, start=1):
            identity = identities[list_index]
            stored_item = item_values.get(identity, {}).get("item")
            if type(stored_item) is not dict:
                continue
            next_position = stored_item["control"].get("next_position")
            if (
                stored_item["control"].get("status") != "verified"
                or type(next_position) is not dict
            ):
                continue
            if next_position.get("scope_terminal") is True:
                continue
            next_identity = _next_same_scope_identity(
                identities,
                list_index,
                identity.scope,
                identity.iteration_vector,
                stored_item["call_path"],
                address_for,
            )
            if next_identity is None or next_identity.node_pointer != next_position.get(
                "node_pointer"
            ):
                if mode in {"from", "resume"} or list_index < selected_index:
                    dynamic_frontier = _earlier_frontier(
                        dynamic_frontier,
                        {
                            "position": position,
                            "node_pointer": next_position.get("node_pointer"),
                            "scope": identity.scope,
                            "iteration_vector": list(identity.iteration_vector),
                            "reason": "future_control_path_unobserved",
                        },
                    )

        if dynamic_frontier is not None:
            for item_values_entry in item_values.values():
                stored_item = item_values_entry.get("item")
                if (
                    type(stored_item) is dict
                    and stored_item["position"] > dynamic_frontier["position"]
                ):
                    stored_item["reachability"] = "dynamic"
            unresolved.append({**dynamic_frontier, "retryable": False})
        return {
            "mode": mode,
            "profile": {
                "profile_id": profile.profile_id,
                "revision": profile.revision,
                "digest": profile.digest,
                "definition_id": root.definition_id,
                "definition_revision": root.revision,
            },
            "target": {
                "run_id": target.run_id,
                "workflow_id": target.workflow_id,
                "execution_id": target.execution_id,
                "selected": _identity_json(invocation),
                "selected_address": selected_address,
            },
            "resume_start": resume_start,
            "items": [item_values[identities[index]]["item"] for index in indices],
            "dynamic": dynamic_frontier is not None,
            "dynamic_frontier": dynamic_frontier,
            "truncated": truncated,
            "unresolved": unresolved,
        }

    def _all_invocations(self, target: InspectionTarget) -> list[NodeInvocationIdentity]:
        rows: list[NodeInvocationIdentity] = []
        offset = 0
        while True:
            page = self._inspector.list_invocations(target, limit=_PAGE_SIZE, offset=offset)
            rows.extend(page)
            if len(page) < _PAGE_SIZE:
                return rows
            offset += len(page)

    def invocations(self, target: InspectionTarget) -> list[NodeInvocationIdentity]:
        """Return the exact ordered invocation identities for an inspected execution."""
        return self._all_invocations(target)

    def invocation_call_path(
        self,
        target: InspectionTarget,
        identity: NodeInvocationIdentity,
        root: StrictDefinitionRevision,
    ) -> list[Json]:
        """Return the pinned child-call path for one saved invocation."""
        inspected, _, _ = self._inspector.inspect_records(target, identity)
        call_path = self._pins.address(inspected.pre.source, root)["calls"]
        if type(call_path) is not list or any(type(item) is not dict for item in call_path):
            raise ExecutionPlanError()
        return call_path

    def _explicit_inputs(
        self,
        explicit_inputs: list[Json],
        root: StrictDefinitionRevision,
        target: InspectionTarget,
        identities: list[NodeInvocationIdentity],
        indices: list[int],
    ) -> dict[str, Json]:
        if type(explicit_inputs) is not list or len(explicit_inputs) > _MAX_PREVIEW_ITEMS:
            raise ExecutionPlanError()
        expected: dict[str, Json] = {}
        for index in indices:
            identity = identities[index]
            inspected, _, _ = self._inspector.inspect_records(target, identity)
            address = self._pins.address(inspected.pre.source, root)
            expected[sha256_json(address)] = address
        result: dict[str, Json] = {}
        for entry in explicit_inputs:
            if type(entry) is not dict or set(entry) != {"address", "value"}:
                raise ExecutionPlanError()
            address = entry["address"]
            if type(address) is not dict or address.get("kind") != "PRE":
                raise ExecutionPlanError()
            key = sha256_json(address)
            if key not in expected or key in result or expected[key] != address:
                raise ExecutionPlanError()
            self._pins.validate_value(root, address, entry["value"])
            result[key] = {"present": True, "value": entry["value"]}
        return result

    def _select_indices(
        self,
        mode: str,
        identities: list[NodeInvocationIdentity],
        selected_index: int,
        selected_post: ExecutionCheckpointRecord | None,
        selected_address: Json,
        root: StrictDefinitionRevision,
        target: InspectionTarget,
    ) -> tuple[list[int], Json | None, Json | None]:
        if mode == "single":
            return [selected_index], None, None
        if mode == "to":
            return list(range(selected_index + 1)), None, None
        if mode == "from":
            return list(range(selected_index, len(identities))), None, None

        if selected_post is None:
            return [], None, _unresolved("resume_post_missing")
        next_value = selected_post.next_position
        if next_value is None or not next_value.present:
            return [], None, _unresolved("resume_next_position_missing")
        valid, summary, reason = self._validate_next_position(
            selected_post, identities[selected_index], selected_address, root
        )
        if not valid:
            return [], summary, _unresolved(reason or "resume_next_position_invalid")
        if summary["scope_terminal"]:
            dynamic = bool(selected_address["calls"] or identities[selected_index].iteration_vector)
            issue = _unresolved("resume_scope_terminal_dynamic") if dynamic else None
            return [], summary, issue
        next_identity = next(
            (
                candidate
                for candidate in identities[selected_index + 1 :]
                if candidate.node_pointer == summary["node_pointer"]
                and candidate.scope == identities[selected_index].scope
                and candidate.iteration_vector == identities[selected_index].iteration_vector
                and self._pins.address(
                    self._inspector.inspect_records(target, candidate)[0].pre.source, root
                )["calls"]
                == selected_address["calls"]
            ),
            None,
        )
        if next_identity is None:
            return [], summary, _unresolved("resume_next_position_not_observed", summary)
        next_index = identities.index(next_identity)
        return list(range(next_index, len(identities))), summary, None

    def _validate_next_position(
        self,
        post: ExecutionCheckpointRecord,
        identity: NodeInvocationIdentity,
        address: Json,
        root: StrictDefinitionRevision,
    ) -> tuple[bool, Json, str | None]:
        raw = post.next_position.value if post.next_position is not None else None
        summary = raw if type(raw) is dict else {"value_present": True}
        if type(raw) is not dict or set(raw) != {
            "scope_node_pointer",
            "task_index",
            "node_pointer",
            "scope_terminal",
        }:
            return False, summary, "resume_next_position_invalid"
        scope_pointer = raw["scope_node_pointer"]
        task_index = raw["task_index"]
        node_pointer = raw["node_pointer"]
        terminal = raw["scope_terminal"]
        if (
            type(scope_pointer) is not str
            or not scope_pointer.startswith("/")
            or type(terminal) is not bool
            or (terminal and (task_index is not None or node_pointer is not None))
            or (
                not terminal
                and (
                    type(task_index) is not int
                    or task_index < 0
                    or type(node_pointer) is not str
                    or not node_pointer.startswith(scope_pointer + "/")
                )
            )
        ):
            return False, summary, "resume_next_position_invalid"
        state = post.control.state
        if (
            not post.control.present
            or type(state) is not dict
            or state.get("scope") != identity.scope
            or state.get("scope_node_pointer") != scope_pointer
            or state.get("node_pointer") != identity.node_pointer
            or state.get("task_ordinal") != identity.ordinal
            or state.get("next_position") != raw
        ):
            return False, summary, "resume_control_unverified"
        current_suffix = identity.node_pointer[len(scope_pointer) + 1 :].split("/")
        if (
            not identity.node_pointer.startswith(scope_pointer + "/")
            or len(current_suffix) != 2
            or not current_suffix[0].isdecimal()
            or type(state.get("task_index")) is not int
            or state.get("task_index") != int(current_suffix[0])
        ):
            return False, summary, "resume_control_unverified"
        if not terminal:
            suffix = node_pointer[len(scope_pointer) + 1 :].split("/")
            if len(suffix) != 2 or suffix[0] != str(task_index):
                return False, summary, "resume_next_position_invalid"
            next_address = {
                **address,
                "node_pointer": node_pointer,
                "ordinal": identity.ordinal + 1,
                "kind": "PRE",
            }
            try:
                self._pins.resolve_address(root, next_address)
            except (InvalidPin, ValueError, KeyError, TypeError):
                return False, summary, "resume_next_position_invalid"
        return (
            True,
            {
                "scope_node_pointer": scope_pointer,
                "task_index": task_index,
                "node_pointer": node_pointer,
                "scope_terminal": terminal,
                "scope": identity.scope,
                "iteration_vector": list(identity.iteration_vector),
            },
            None,
        )

    def _input_resolution(
        self,
        explicit: Json | None,
        pre_pin: Json | None,
        pre_record: ExecutionCheckpointRecord,
        task: Json,
        identity: NodeInvocationIdentity,
        index: int,
        identities: list[NodeInvocationIdentity],
        item_values: dict[NodeInvocationIdentity, Json],
        pins: Json,
        root: StrictDefinitionRevision,
        record_for: Any,
        address_for: Any,
        analyze_recovery: Any,
    ) -> Json:
        if explicit is not None:
            return {"source": "explicit", **explicit, "status": "planned"}
        if pre_pin is not None:
            return {
                "source": "PIN",
                "present": True,
                "value": pre_pin["value"],
                "status": "planned",
            }

        def saved_input(reason: str | None = None) -> Json:
            value = pre_record.effective_input
            if value is None or not value.present:
                result: Json = {"source": "evaluation", "present": False, "status": "planned"}
                if reason is not None:
                    result["reason"] = reason
                return result
            result = {
                "source": "inherited",
                "present": True,
                "value": value.value,
                "from": _identity_json(identity),
                "origin": pre_record.input_origin,
                "status": "planned",
            }
            if reason is not None:
                result["reason"] = reason
            return result

        def pending_evaluation(reason: str) -> Json:
            return {
                "source": "evaluation",
                "present": False,
                "status": "planned",
                "reason": reason,
            }

        input_config = task.get("input", {})
        input_expression = type(input_config) is dict and "from" in input_config
        call_path = address_for(identity)[0]["calls"]
        prior_index = next(
            (
                candidate_index
                for candidate_index in range(index - 1, -1, -1)
                if identities[candidate_index].scope == identity.scope
                and identities[candidate_index].iteration_vector == identity.iteration_vector
                and address_for(identities[candidate_index])[0]["calls"] == call_path
            ),
            None,
        )
        if prior_index is None:
            return saved_input()
        prior = identities[prior_index]
        prior_value = item_values.get(prior)
        if prior_value is not None:
            if prior_value["action"] == "unresolved":
                return {
                    "source": "inherited",
                    "status": "unresolved",
                    "reason": "upstream_state_unresolved",
                    "from": _identity_json(prior),
                }
            if prior_value["output"] is not None:
                output = prior_value["output"]
                if input_expression:
                    return pending_evaluation("input_expression_uses_changed_context")
                return {
                    "source": "inherited",
                    "present": output["present"],
                    **({"value": output["value"]} if output["present"] else {}),
                    "from": _identity_json(prior),
                    "status": "planned" if output["present"] else "unresolved",
                }
            return pending_evaluation("upstream_node_planned")

        _, _, prior_post = record_for(prior)
        prior_pre_address, prior_post_address, _ = address_for(prior)
        prior_post_pin = pins.get(sha256_json(prior_post_address))
        if prior_post_pin is not None:
            checked = self._pins.validate_pin(root, prior_post_pin)
            _, prior_task, _ = self._pins.resolve_address(root, prior_pre_address)
            prior_control = self._control_summary(prior, prior_post, root, prior_pre_address)
            evidence = _post_evidence(
                prior_post, prior_task, prior_control, prior, analyze_recovery
            )
            if not evidence["sufficient"]:
                return {
                    "source": "inherited",
                    "status": "unresolved",
                    "reason": evidence["reason"],
                    "from": _identity_json(prior),
                }
            if input_expression:
                recorded_output = prior_post.effective_output if prior_post is not None else None
                if (
                    recorded_output is None
                    or not recorded_output.present
                    or canonical_json(checked["value"]) != canonical_json(recorded_output.value)
                ):
                    return pending_evaluation("input_expression_after_output_pin")
                return saved_input()
            return {
                "source": "inherited",
                "present": True,
                "value": checked["value"],
                "from": _identity_json(prior),
                "via": "OUTPUT_PIN",
                "status": "planned",
            }
        if input_expression:
            return saved_input()
        if prior_post is not None and prior_post.effective_output is not None:
            output = prior_post.effective_output
            if output.present:
                return {
                    "source": "inherited",
                    "present": True,
                    "value": output.value,
                    "from": _identity_json(prior),
                    "origin": prior_post.output_origin,
                    "status": "planned",
                }
            return {
                "source": "evaluation",
                "status": "planned",
                "reason": "upstream_output_missing",
            }
        return saved_input("upstream_state_unavailable")

    def _output_resolution(
        self,
        output_pin: Json | None,
        post: ExecutionCheckpointRecord | None,
        task: Json,
        control: Json,
        identity: NodeInvocationIdentity,
        analyze_recovery: Any,
    ) -> tuple[Json | None, str, str | None, Json | None]:
        if output_pin is None:
            return None, "execute", None, None
        evidence = _post_evidence(post, task, control, identity, analyze_recovery)
        output = {
            "source": "PIN",
            "present": True,
            "value": output_pin["value"],
            "status": "skip_candidate" if evidence["sufficient"] else "unresolved",
        }
        if evidence["sufficient"]:
            return output, "skip_candidate", None, evidence
        return output, "unresolved", evidence["reason"], evidence

    def _control_summary(
        self,
        identity: NodeInvocationIdentity,
        post: ExecutionCheckpointRecord | None,
        root: StrictDefinitionRevision,
        address: Json,
    ) -> Json:
        if post is None:
            return {"status": "not_recorded"}
        if post.next_position is None or not post.next_position.present:
            return {"status": "missing", "checkpoint_sha256": post.checkpoint_sha256}
        valid, position, reason = self._validate_next_position(post, identity, address, root)
        if not valid:
            return {
                "status": "invalid",
                "reason": reason,
                "checkpoint_sha256": post.checkpoint_sha256,
            }
        state = post.control.state if type(post.control.state) is dict else {}
        return {
            "status": "verified",
            "version": post.control.version,
            "state": state.get("state") if type(state.get("state")) is str else None,
            "branch": state.get("branch") if type(state.get("branch")) is str else None,
            "next_position": position,
            "checkpoint_sha256": post.checkpoint_sha256,
        }


def _identity_json(identity: NodeInvocationIdentity) -> Json:
    value = asdict(identity)
    value["iteration_vector"] = list(identity.iteration_vector)
    return value


def _task_kind(task: Json) -> str:
    called = task.get("call")
    if type(called) is str:
        return called
    for key in ("switch", "for", "do", "set"):
        if key in task:
            return key
    return "unknown"


def _next_same_scope_identity(
    identities: list[NodeInvocationIdentity],
    index: int,
    scope: str,
    iteration_vector: tuple[int, ...],
    call_path: Json,
    address_for: Callable[[NodeInvocationIdentity], tuple[Json, Json, Json]],
) -> NodeInvocationIdentity | None:
    return next(
        (
            identity
            for identity in identities[index + 1 :]
            if identity.scope == scope
            and identity.iteration_vector == iteration_vector
            and address_for(identity)[0]["calls"] == call_path
        ),
        None,
    )


def _post_evidence(
    post: ExecutionCheckpointRecord | None,
    task: Json,
    control: Json,
    identity: NodeInvocationIdentity,
    analyze_recovery: Callable[[], RecoveryAnalysis | None],
) -> Json:
    if post is None:
        return {
            "sufficient": False,
            "reason": "post_checkpoint_missing",
            "checks": {
                "output": {"status": "missing"},
                "origin": {"status": "missing"},
                "variables": {"status": "missing"},
                "control": {"status": "missing"},
                "side_effect": {"status": "unknown"},
            },
        }

    output_present = post.effective_output is not None and post.effective_output.present
    origin_present = post.output_origin is not None
    variables_present = post.variables.present
    control_status = control.get("status")
    side_effect = _side_effect_evidence(task, post, identity, analyze_recovery)
    checks = {
        "output": {"status": "verified" if output_present else "missing"},
        "origin": {"status": "verified" if origin_present else "missing"},
        "variables": {"status": "verified" if variables_present else "missing"},
        "control": {
            "status": control_status if control_status in {"verified", "invalid"} else "missing",
            **({"reason": control["reason"]} if "reason" in control else {}),
        },
        "side_effect": side_effect,
    }
    if not output_present:
        reason = "post_output_missing"
    elif not origin_present:
        reason = "post_origin_missing"
    elif not variables_present:
        reason = "post_variables_missing"
    elif checks["control"]["status"] != "verified":
        reason = "post_control_invalid" if control_status == "invalid" else "post_control_missing"
    elif side_effect["status"] not in {"verified", "not_required"}:
        reason = f"side_effect_evidence_{side_effect['status']}"
    else:
        reason = None

    evidence: Json = {
        "sufficient": reason is None,
        "checks": checks,
        "checkpoint_sha256": post.checkpoint_sha256,
        "evidence_count": len(post.evidence_refs),
    }
    if post.output_origin is not None:
        evidence["output_origin"] = post.output_origin
    if reason is not None:
        evidence["reason"] = reason
    return evidence


def _side_effect_evidence(
    task: Json,
    post: ExecutionCheckpointRecord,
    identity: NodeInvocationIdentity,
    analyze_recovery: Callable[[], RecoveryAnalysis | None],
) -> Json:
    call = task.get("call")
    evidence_types = sorted({reference.evidence_type for reference in post.evidence_refs})
    if type(call) is not str or call == "codexbridge-loop-control":
        return {
            "status": "not_required",
            "required_types": [],
            "present_types": evidence_types,
        }

    required_by_call = {
        "codexbridge-variable": {"variable-mutation"},
        "codexbridge-workflow": {"d6-child-ledger-receipt", "d6-child-dbos-workflow"},
    }
    required: set[str] | None
    if call == "codexbridge-agent":
        call_options = task.get("with")
        operation = (
            call_options.get("operation", "invoke") if type(call_options) is dict else "invoke"
        )
        required = {"agent-request", "agent-result"}
        if operation in {"invoke", "interrupt"}:
            required.add("agent-dispatch-receipt")
    else:
        required = required_by_call.get(call)
    if required is None:
        required = set(evidence_types)
    if not required:
        return {
            "status": "missing",
            "required_types": ["any-checkpoint-evidence"],
            "present_types": evidence_types,
            "missing_types": ["any-checkpoint-evidence"],
            "verification": {},
        }

    analysis: RecoveryAnalysis | None = None
    analysis_loaded = False
    verification: dict[str, str] = {}
    for evidence_type in sorted(required):
        references = [
            reference
            for reference in post.evidence_refs
            if reference.evidence_type == evidence_type
        ]
        if not references:
            verification[evidence_type] = "missing"
            continue
        if not analysis_loaded:
            analysis = analyze_recovery()
            analysis_loaded = True
        if analysis is None:
            verification[evidence_type] = "unavailable"
            continue
        if analysis.binding_status != "verified":
            verification[evidence_type] = analysis.binding_status
            continue
        reference_statuses: list[str] = []
        for reference in references:
            findings = [
                finding
                for finding in analysis.evidence
                if finding.evidence_type == evidence_type
                and finding.execution_id == identity.execution_id
                and finding.invocation_id == identity.invocation_id
                and finding.node_pointer == identity.node_pointer
                and finding.digest_sha256 == reference.digest_sha256
            ]
            if not findings:
                reference_statuses.append("missing")
            else:
                reference_statuses.extend(finding.status for finding in findings)
        verification[evidence_type] = next(
            (
                status
                for status in ("mismatch", "unavailable", "unsupported", "missing")
                if status in reference_statuses
            ),
            "verified",
        )

    reparse_reason: str | None = None
    if call == "codexbridge-agent":
        agent_results = [
            reference
            for reference in post.evidence_refs
            if reference.evidence_type == "agent-result"
        ]
        if not agent_results:
            verification["agent_saved_text_reparse"] = "missing"
        elif not analysis_loaded:
            analysis = analyze_recovery()
            analysis_loaded = True
        if agent_results and analysis is None:
            verification["agent_saved_text_reparse"] = "unavailable"
        elif agent_results and analysis is not None:
            reparse_statuses: list[str] = []
            for reference in agent_results:
                identity_payload = reference.identity
                invocation_id = (
                    identity_payload.get("invocation_id")
                    if type(identity_payload) is dict
                    else None
                )
                if type(invocation_id) is not str or not invocation_id:
                    reparse_statuses.append("missing")
                    continue
                findings = [
                    finding
                    for finding in analysis.evidence
                    if finding.evidence_type == "agent_saved_text"
                    and finding.execution_id == identity.execution_id
                    and finding.invocation_id == invocation_id
                    and finding.node_pointer == identity.node_pointer
                    and finding.digest_sha256 == reference.digest_sha256
                ]
                if not findings:
                    reparse_statuses.append("missing")
                else:
                    reparse_statuses.extend(finding.status for finding in findings)
                    if reparse_reason is None:
                        reason_code = getattr(findings[0], "reason_code", None)
                        if type(reason_code) is str:
                            reparse_reason = reason_code
            verification["agent_saved_text_reparse"] = next(
                (
                    status
                    for status in ("mismatch", "unavailable", "unsupported", "missing")
                    if status in reparse_statuses
                ),
                "verified",
            )

    status = next(
        (
            value
            for value in ("mismatch", "unavailable", "unsupported", "missing")
            if value in verification.values()
        ),
        "verified",
    )
    missing = sorted(
        evidence_type for evidence_type, value in verification.items() if value == "missing"
    )
    result = {
        "status": status,
        "required_types": sorted(required),
        "present_types": evidence_types,
        **({"missing_types": missing} if missing else {}),
        "verification": verification,
    }
    if reparse_reason is not None:
        result["agent_reparse_reason"] = reparse_reason
    return result


def _earlier_frontier(current: Json | None, candidate: Json) -> Json:
    if current is None or candidate["position"] < current["position"]:
        return candidate
    return current


def _unresolved(reason: str, start: Json | None = None) -> Json:
    result: Json = {"reason": reason, "retryable": False}
    if start is not None:
        result["start"] = start
    return result
