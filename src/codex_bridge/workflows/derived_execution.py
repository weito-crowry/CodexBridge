"""Fixed partial Workflow plans and their strict-run projection."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from .contracts import canonical_json, sha256_json
from .execution_checkpoints import ExecutionCheckpointRecord, NodeInvocationIdentity

if TYPE_CHECKING:
    from .data_inspector import DataInspector, InspectionTarget

Json = dict[str, Any]
_ROOT_POINTER = re.compile(r"/do/(0|[1-9][0-9]*)/([^/]+)\Z", re.ASCII)
_MUTATION_KEY = re.compile(r"mutation-[0-9a-f]{64}\Z", re.ASCII)
_SUPPORTED_MODES = frozenset({"single", "to", "from", "resume"})
_NO_OUTPUT_OVERRIDE = object()


class DerivedExecutionError(ValueError):
    """A saved preview cannot be projected into the existing strict interpreter."""


def prepare_derived_execution(
    *,
    plan: Json,
    inspector: DataInspector,
    target: InspectionTarget,
    selected: NodeInvocationIdentity,
    binding: Any,
    definition: Json | None = None,
    prefix_plan: Json | None = None,
    call_path_for: Callable[[NodeInvocationIdentity], list[Any]] | None = None,
) -> Json:
    """Bind a resolved preview to exact source checkpoints without writing the source run."""
    plan = _resolve_terminal_output_pin_frontier(plan, inspector, target)
    if (
        type(plan) is not dict
        or plan.get("mode") not in _SUPPORTED_MODES
        or plan.get("dynamic") is not False
        or plan.get("truncated") is not False
        or plan.get("unresolved") != []
        or type(plan.get("items")) is not list
        or not plan["items"]
        or type(plan.get("target")) is not dict
        or plan["target"].get("selected") != _identity_json(selected)
    ):
        raise DerivedExecutionError()

    all_invocations = _all_invocations(inspector, target)
    selected_indices: list[int] = []
    selected_identities: list[NodeInvocationIdentity] = []
    for item in plan["items"]:
        if type(item) is not dict or type(item.get("identity")) is not dict:
            raise DerivedExecutionError()
        identity = _identity_from_json(item["identity"])
        index = _find_identity(all_invocations, identity)
        if index is None:
            raise DerivedExecutionError()
        selected_indices.append(index)
        selected_identities.append(identity)
    if selected_indices != sorted(selected_indices):
        raise DerivedExecutionError()

    if selected_indices != list(range(selected_indices[0], selected_indices[-1] + 1)):
        raise DerivedExecutionError()
    selected_index = _find_identity(all_invocations, selected)
    if selected_index is None:
        raise DerivedExecutionError()
    if plan["mode"] == "single" and selected_indices != [selected_index]:
        raise DerivedExecutionError()
    if plan["mode"] == "to" and selected_indices != list(range(selected_index + 1)):
        raise DerivedExecutionError()
    if plan["mode"] == "from" and selected_indices != list(
        range(selected_index, len(all_invocations))
    ):
        raise DerivedExecutionError()
    if plan.get("resolved_frontier") is not None and not _valid_terminal_output_pin_frontier(
        plan.get("resolved_frontier"), plan.get("items")
    ):
        raise DerivedExecutionError()
    if plan["mode"] == "resume":
        _, selected_post_for_resume = inspector.inspect_records(target, selected)[1:]
        resume_position = (
            selected_post_for_resume.next_position if selected_post_for_resume is not None else None
        )
        selected_address = plan["target"].get("selected_address")
        next_call_path = (
            selected_address.get("calls")
            if type(selected_address) is dict
            else ([] if target.execution_id == target.run_id else None)
        )
        next_identity_index = None
        if (
            resume_position is not None
            and resume_position.present
            and type(resume_position.value) is dict
            and type(next_call_path) is list
        ):
            next_identity_index = next(
                (
                    index
                    for index, identity in enumerate(
                        all_invocations[selected_index + 1 :], start=selected_index + 1
                    )
                    if identity.node_pointer == resume_position.value.get("node_pointer")
                    and identity.scope == selected.scope
                    and identity.iteration_vector == selected.iteration_vector
                    and identity.definition_id == selected.definition_id
                    and identity.definition_revision == selected.definition_revision
                    and identity.execution_id == selected.execution_id
                ),
                None,
            )
        if (
            resume_position is None
            or not resume_position.present
            or type(resume_position.value) is not dict
            or resume_position.value.get("scope_terminal") is not False
            or next_identity_index is None
            or selected_indices != list(range(next_identity_index, len(all_invocations)))
        ):
            raise DerivedExecutionError()
    plan_target = plan["target"]
    if (
        plan_target.get("run_id") != target.run_id
        or plan_target.get("workflow_id") != target.workflow_id
        or plan_target.get("execution_id") != target.execution_id
    ):
        raise DerivedExecutionError()

    prefix_identities = all_invocations[: selected_indices[0]]
    prefix_items: dict[str, Json] = {}
    prefix_plan_valid = (
        type(prefix_plan) is dict
        and prefix_plan.get("mode") == "to"
        and prefix_plan.get("dynamic") is False
        and prefix_plan.get("truncated") is False
        and prefix_plan.get("unresolved") == []
        and type(prefix_plan.get("items")) is list
        and len(prefix_plan["items"]) == len(prefix_identities)
    )
    if prefix_identities and prefix_plan_valid:
        assert type(prefix_plan) is dict and type(prefix_plan["items"]) is list
        for expected, item in zip(prefix_identities, prefix_plan["items"], strict=True):
            if type(item) is not dict or _identity_from_json(item.get("identity")) != expected:
                raise DerivedExecutionError()
            prefix_items[_identity_key(expected)] = item
    elif prefix_identities and any(_root_task_index(item) is None for item in prefix_identities):
        raise DerivedExecutionError()

    call_paths: dict[NodeInvocationIdentity, list[Any]] = {}
    prefix_path_items: list[Json] = []
    if prefix_plan_valid:
        assert type(prefix_plan) is dict and type(prefix_plan["items"]) is list
        prefix_path_items = prefix_plan["items"]
    path_items = prefix_path_items + plan["items"]
    for item in path_items:
        if type(item) is not dict:
            raise DerivedExecutionError()
        identity = _identity_from_json(item.get("identity"))
        call_path = item.get("call_path")
        if type(call_path) is not list:
            if _root_task_index(identity) is None:
                raise DerivedExecutionError()
            call_path = []
        previous_path = call_paths.get(identity)
        if previous_path is not None and previous_path != call_path:
            raise DerivedExecutionError()
        call_paths[identity] = copy.deepcopy(call_path)
    selected_address = plan["target"].get("selected_address")
    if type(selected_address) is dict and type(selected_address.get("calls")) is list:
        previous_path = call_paths.get(selected)
        if previous_path is not None and previous_path != selected_address["calls"]:
            raise DerivedExecutionError()
        call_paths[selected] = copy.deepcopy(selected_address["calls"])
    for identity in prefix_identities:
        if _root_task_index(identity) is not None:
            call_paths.setdefault(identity, [])
    if any(identity not in call_paths for identity in prefix_identities):
        raise DerivedExecutionError()

    source_refs: dict[str, Json] = {}
    source_records: dict[
        str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]
    ] = {}

    def add_reference(
        identity: NodeInvocationIdentity,
        *,
        role: str,
        require_post: bool,
    ) -> tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]:
        key = _identity_key(identity)
        inspected, pre, post = inspector.inspect_records(target, identity)
        del inspected
        if pre is None or (require_post and post is None):
            raise DerivedExecutionError()
        if require_post:
            if (
                pre.effective_input is None
                or not pre.effective_input.present
                or not pre.variables.present
                or post is None
                or post.effective_output is None
                or not post.effective_output.present
                or not post.variables.present
                or not post.control.present
                or post.next_position is None
                or not post.next_position.present
            ):
                raise DerivedExecutionError()
        reference: Json = {
            "identity": _identity_json(identity),
            "node_index": _root_task_index(identity),
            "sequence": all_invocations.index(identity) + 1,
            "role": role,
            "pre_checkpoint_sha256": pre.checkpoint_sha256,
            "post_checkpoint_sha256": post.checkpoint_sha256 if post is not None else None,
        }
        existing = source_refs.get(key)
        if existing is not None:
            if existing["pre_checkpoint_sha256"] != reference["pre_checkpoint_sha256"]:
                raise DerivedExecutionError()
            if post is not None:
                existing["post_checkpoint_sha256"] = post.checkpoint_sha256
            if role not in existing["roles"]:
                existing["roles"].append(role)
        else:
            reference["roles"] = [role]
            source_refs[key] = reference
        source_records[key] = (pre, post)
        return pre, post

    prefix_refs: list[Json] = []
    for index, identity in enumerate(prefix_identities):
        pre, post = add_reference(identity, role="replay_prefix", require_post=True)
        assert post is not None
        if not _verified_next_identity(
            inspector,
            target,
            all_invocations,
            index,
            call_paths,
            call_path_for,
        ):
            raise DerivedExecutionError()
        prefix_refs.append(
            {
                "identity": _identity_json(identity),
                "node_index": _root_task_index(identity),
                "sequence": index + 1,
                "pre_checkpoint_sha256": pre.checkpoint_sha256,
                "post_checkpoint_sha256": post.checkpoint_sha256,
                **(
                    {
                        "state_evidence": copy.deepcopy(
                            prefix_items[_identity_key(identity)].get("state_evidence")
                        )
                    }
                    if _identity_key(identity) in prefix_items
                    and prefix_items[_identity_key(identity)].get("state_evidence") is not None
                    else {}
                ),
            }
        )

    for item, identity in zip(plan["items"], selected_identities, strict=True):
        action = item.get("action")
        input_value = item.get("input")
        if type(input_value) is not dict or input_value.get("status") != "planned":
            raise DerivedExecutionError()
        if action not in {"execute", "reuse", "skip_candidate"}:
            raise DerivedExecutionError()
        control_item = item.get("task_kind") in {"switch", "for", "do", "codexbridge-loop-control"}
        if (
            item.get("task_kind")
            in {
                "codex-job",
                "codexbridge-agent",
                "codexbridge-command",
                "codexbridge-git",
                "codexbridge-workflow",
            }
            and action == "execute"
        ):
            raise DerivedExecutionError()
        if action in {"reuse", "skip_candidate"}:
            output = item.get("output")
            if (
                type(output) is not dict
                or output.get("present") is not True
                or "value" not in output
            ):
                raise DerivedExecutionError()
        if action == "skip_candidate":
            evidence = item.get("state_evidence")
            if type(evidence) is not dict or evidence.get("sufficient") is not True:
                raise DerivedExecutionError()
        if input_value.get("source") in {"explicit", "PIN", "inherited"} and (
            input_value.get("present") is not True or "value" not in input_value
        ):
            raise DerivedExecutionError()
        _, post_record = add_reference(
            identity,
            role="planned",
            require_post=action in {"reuse", "skip_candidate"} or control_item,
        )
        if action == "reuse":
            output = item.get("output")
            if (
                post_record is None
                or post_record.effective_output is None
                or not post_record.effective_output.present
                or type(output) is not dict
                or canonical_json(output.get("value"))
                != canonical_json(post_record.effective_output.value)
            ):
                raise DerivedExecutionError()

    selected_record = add_reference(selected, role="selected", require_post=False)
    selected_pre, selected_post = selected_record
    source = {
        "run_id": target.run_id,
        "workflow_id": target.workflow_id,
        "execution_id": target.execution_id,
        "definition_id": binding.definition_id,
        "definition_revision": binding.definition_revision,
        "contract_sha256": binding.contract_sha256,
        "binding_digest": binding.binding_digest,
        "normalized_input_sha256": binding.normalized_input_sha256,
        "profile_id": plan["profile"]["profile_id"],
        "profile_revision": plan["profile"]["revision"],
        "profile_digest": plan["profile"]["digest"],
        "checkpoint_identity": {
            "identity": _identity_json(selected),
            "kind": "POST" if selected_post is not None else "PRE",
            "checkpoint_sha256": (
                selected_post.checkpoint_sha256
                if selected_post is not None
                else selected_pre.checkpoint_sha256
            ),
        },
    }
    body: Json = {
        "schema_version": 2,
        "source": source,
        "mode": plan["mode"],
        "plan": plan,
        "replay_prefix": prefix_refs,
        "source_checkpoints": list(source_refs.values()),
    }
    result = {**body, "plan_digest": sha256_json(body)}
    validate_derived_execution(result)
    if definition is not None and not requires_dynamic_derived_projection(result, definition):
        identities = [
            _identity_from_json(reference["identity"]) for reference in result["source_checkpoints"]
        ]
        if all(_root_task_index(identity) is not None for identity in identities):
            root_records: dict[
                str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]
            ] = {}
            for reference in result["source_checkpoints"]:
                identity = _identity_from_json(reference["identity"])
                root_records[identity.node_pointer] = source_records[_identity_key(identity)]
            project_derived_definition(definition, result, root_records)
    return result


def validate_derived_execution(value: object) -> Json:
    if type(value) is not dict or set(value) != {
        "schema_version",
        "source",
        "mode",
        "plan",
        "replay_prefix",
        "source_checkpoints",
        "plan_digest",
    }:
        raise DerivedExecutionError()
    schema_version = value.get("schema_version")
    if schema_version not in {1, 2} or value.get("mode") not in _SUPPORTED_MODES:
        raise DerivedExecutionError()
    source = value.get("source")
    plan = value.get("plan")
    if type(source) is not dict or type(plan) is not dict:
        raise DerivedExecutionError()
    for name in (
        "run_id",
        "workflow_id",
        "execution_id",
        "definition_id",
        "contract_sha256",
        "binding_digest",
        "normalized_input_sha256",
        "profile_id",
        "profile_digest",
    ):
        if type(source.get(name)) is not str or not source[name]:
            raise DerivedExecutionError()
    for name in (
        "contract_sha256",
        "binding_digest",
        "normalized_input_sha256",
        "profile_digest",
    ):
        if not _is_sha256(source.get(name)):
            raise DerivedExecutionError()
    if (
        type(source.get("definition_revision")) is not int
        or source["definition_revision"] < 1
        or type(source.get("profile_revision")) is not int
        or source["profile_revision"] < 1
        or plan.get("mode") != value["mode"]
        or type(value.get("replay_prefix")) is not list
        or type(value.get("source_checkpoints")) is not list
        or not _is_sha256(value.get("plan_digest"))
        or plan.get("dynamic") is not False
        or plan.get("truncated") is not False
        or plan.get("unresolved") != []
        or type(plan.get("items")) is not list
        or not plan["items"]
    ):
        raise DerivedExecutionError()
    if plan.get("resolved_frontier") is not None and (
        plan.get("dynamic_frontier") is not None
        or not _valid_terminal_output_pin_frontier(plan.get("resolved_frontier"), plan.get("items"))
    ):
        raise DerivedExecutionError()
    profile = plan.get("profile")
    plan_target = plan.get("target")
    if (
        type(profile) is not dict
        or profile.get("profile_id") != source["profile_id"]
        or profile.get("revision") != source["profile_revision"]
        or profile.get("digest") != source["profile_digest"]
        or profile.get("definition_id") != source["definition_id"]
        or profile.get("definition_revision") != source["definition_revision"]
        or type(plan_target) is not dict
        or plan_target.get("run_id") != source["run_id"]
        or plan_target.get("workflow_id") != source["workflow_id"]
        or plan_target.get("execution_id") != source["execution_id"]
        or type(plan_target.get("selected")) is not dict
    ):
        raise DerivedExecutionError()
    target = source.get("checkpoint_identity")
    if (
        type(target) is not dict
        or set(target) != {"identity", "kind", "checkpoint_sha256"}
        or target.get("kind") not in {"PRE", "POST"}
        or not _is_sha256(target.get("checkpoint_sha256"))
        or type(target.get("identity")) is not dict
        or target["identity"] != plan_target["selected"]
    ):
        raise DerivedExecutionError()
    references: dict[str, Json] = {}
    sequences: dict[int, str] = {}
    for reference in value["source_checkpoints"]:
        expected_fields = {
            "identity",
            "node_index",
            "role",
            "roles",
            "pre_checkpoint_sha256",
            "post_checkpoint_sha256",
        }
        if schema_version == 2:
            expected_fields.add("sequence")
        if type(reference) is not dict or set(reference) != expected_fields:
            raise DerivedExecutionError()
        identity = _identity_from_json(reference["identity"])
        index = _root_task_index(identity)
        if (
            reference.get("node_index") != index
            or (schema_version == 1 and index is None)
            or identity.execution_id != source["execution_id"]
            or identity.definition_id != source["definition_id"]
            or identity.definition_revision != source["definition_revision"]
            or not _is_sha256(reference.get("pre_checkpoint_sha256"))
            or (
                reference.get("post_checkpoint_sha256") is not None
                and not _is_sha256(reference.get("post_checkpoint_sha256"))
            )
            or type(reference.get("roles")) is not list
            or not reference["roles"]
            or any(
                role not in {"replay_prefix", "planned", "selected"} for role in reference["roles"]
            )
            or reference.get("role") != reference["roles"][0]
        ):
            raise DerivedExecutionError()
        key = _identity_key(identity)
        if key in references:
            raise DerivedExecutionError()
        if schema_version == 2:
            sequence = reference.get("sequence")
            if type(sequence) is not int or sequence < 1 or sequence in sequences:
                raise DerivedExecutionError()
            sequences[sequence] = key
        references[key] = reference
    if schema_version == 2 and sequences:
        sequence_values = sorted(sequences)
        if sequence_values != list(range(sequence_values[0], sequence_values[-1] + 1)):
            raise DerivedExecutionError()
    plan_indices: list[int] = []
    plan_sequences: list[int] = []
    for item in plan["items"]:
        if type(item) is not dict:
            raise DerivedExecutionError()
        identity = _identity_from_json(item.get("identity"))
        index = _root_task_index(identity)
        reference = references.get(_identity_key(identity))
        input_value = item.get("input")
        action = item.get("action")
        if (
            (schema_version == 1 and index is None)
            or identity.execution_id != source["execution_id"]
            or identity.definition_id != source["definition_id"]
            or identity.definition_revision != source["definition_revision"]
            or reference is None
            or "planned" not in reference["roles"]
            or type(input_value) is not dict
            or input_value.get("status") != "planned"
            or input_value.get("source") not in {"explicit", "PIN", "inherited", "evaluation"}
            or action not in {"execute", "reuse", "skip_candidate"}
        ):
            raise DerivedExecutionError()
        if input_value["source"] in {"explicit", "PIN", "inherited"} and (
            input_value.get("present") is not True or "value" not in input_value
        ):
            raise DerivedExecutionError()
        if input_value["source"] == "evaluation" and (
            type(input_value.get("present")) is not bool
            or (input_value["present"] is True and "value" not in input_value)
            or (input_value["present"] is False and "value" in input_value)
        ):
            raise DerivedExecutionError()
        if action in {"reuse", "skip_candidate"}:
            output = item.get("output")
            if (
                type(output) is not dict
                or output.get("present") is not True
                or "value" not in output
                or reference.get("post_checkpoint_sha256") is None
            ):
                raise DerivedExecutionError()
        if action == "skip_candidate" or (action == "reuse" and item.get("task_kind") != "set"):
            evidence = item.get("state_evidence")
            if not _verified_state_evidence(evidence, reference.get("post_checkpoint_sha256")):
                raise DerivedExecutionError()
        plan_indices.append(index if index is not None else -1)
        plan_sequences.append(
            reference["sequence"] if schema_version == 2 else cast(int, index) + 1
        )
        if "sequence" in item and item["sequence"] != plan_sequences[-1]:
            raise DerivedExecutionError()
    if schema_version == 2 and plan_sequences:
        if plan_sequences != list(range(plan_sequences[0], plan_sequences[-1] + 1)):
            raise DerivedExecutionError()
    if schema_version == 1 and plan_indices != list(range(plan_indices[0], plan_indices[-1] + 1)):
        raise DerivedExecutionError()
    for reference in value["replay_prefix"]:
        expected_prefix_fields = {
            "identity",
            "node_index",
            "pre_checkpoint_sha256",
            "post_checkpoint_sha256",
        }
        if schema_version == 2:
            expected_prefix_fields.add("sequence")
            if type(reference) is dict and "state_evidence" in reference:
                expected_prefix_fields.add("state_evidence")
        if type(reference) is not dict or set(reference) != expected_prefix_fields:
            raise DerivedExecutionError()
        identity = _identity_from_json(reference["identity"])
        saved = references.get(_identity_key(identity))
        if (
            saved is None
            or "replay_prefix" not in saved["roles"]
            or reference["node_index"] != saved["node_index"]
            or reference["pre_checkpoint_sha256"] != saved["pre_checkpoint_sha256"]
            or reference["post_checkpoint_sha256"] != saved["post_checkpoint_sha256"]
            or not _is_sha256(reference.get("post_checkpoint_sha256"))
            or (schema_version == 2 and reference.get("sequence") != saved.get("sequence"))
        ):
            raise DerivedExecutionError()
        if schema_version == 2 and "state_evidence" in reference:
            evidence = reference["state_evidence"]
            if not _verified_state_evidence(evidence, reference["post_checkpoint_sha256"]):
                raise DerivedExecutionError()
    selected_reference = references.get(_identity_key(_identity_from_json(target["identity"])))
    digest_name = "post_checkpoint_sha256" if target["kind"] == "POST" else "pre_checkpoint_sha256"
    if (
        selected_reference is None
        or "selected" not in selected_reference["roles"]
        or selected_reference.get(digest_name) != target["checkpoint_sha256"]
    ):
        raise DerivedExecutionError()
    body = {key: item for key, item in value.items() if key != "plan_digest"}
    if sha256_json(body) != value["plan_digest"]:
        raise DerivedExecutionError()
    return copy.deepcopy(value)


def requires_dynamic_derived_projection(
    execution: Json,
    definition: Json | None = None,
) -> bool:
    """Whether static root-task replacement would lose an execution position."""
    identities = [
        _identity_from_json(reference["identity"]) for reference in execution["source_checkpoints"]
    ]
    if any(_root_task_index(identity) is None for identity in identities):
        return True
    if len({identity.node_pointer for identity in identities}) != len(identities):
        return True
    if any(
        item.get("task_kind")
        in {"switch", "for", "do", "codexbridge-loop-control", "codexbridge-workflow"}
        for item in execution["plan"]["items"]
    ):
        return True
    if definition is not None:
        task_specs = _definition_task_specs(definition)
        for reference in execution["replay_prefix"]:
            identity = _identity_from_json(reference["identity"])
            task_spec = task_specs.get(identity.node_pointer)
            if task_spec is not None and _task_kind(task_spec) in {
                "switch",
                "for",
                "do",
                "codexbridge-loop-control",
            }:
                return True
    return False


def project_derived_execution_overlay(
    execution: Json,
    task_map: Mapping[str, tuple[str, str, Json]],
    source_records: Mapping[
        str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]
    ],
) -> tuple[
    dict[tuple[str, str, tuple[int, ...], int], Json], tuple[str, str, tuple[int, ...], int]
]:
    """Pin each replayed nested or repeated invocation independently by identity."""
    validate_derived_execution(execution)
    overlay: dict[tuple[str, str, tuple[int, ...], int], Json] = {}

    def add(identity_value: object, task_spec: Json) -> NodeInvocationIdentity:
        identity = _identity_from_json(identity_value)
        if identity.node_pointer not in task_map:
            raise DerivedExecutionError()
        key = (identity.node_pointer, identity.scope, identity.iteration_vector, identity.ordinal)
        if key in overlay:
            raise DerivedExecutionError()
        overlay[key] = copy.deepcopy(task_spec)
        return identity

    for reference in execution["replay_prefix"]:
        identity = _identity_from_json(reference["identity"])
        records = source_records.get(_identity_key(identity))
        task = task_map.get(identity.node_pointer)
        if records is None or task is None or records[1] is None:
            raise DerivedExecutionError()
        task_name, _operation, task_spec = task
        control_kind = _task_kind(task_spec) in {
            "switch",
            "for",
            "do",
            "codexbridge-loop-control",
        }
        replay_task = (
            {task_name: copy.deepcopy(task_spec)}
            if control_kind
            else _replay_task(task_name, task_spec, records[0], records[1])
        )
        add(reference["identity"], replay_task[task_name])

    for item in execution["plan"]["items"]:
        identity = _identity_from_json(item["identity"])
        records = source_records.get(_identity_key(identity))
        task = task_map.get(identity.node_pointer)
        if records is None or task is None:
            raise DerivedExecutionError()
        task_name, _operation, task_spec = task
        task_kind = _task_kind(task_spec)
        if item.get("task_kind") != task_kind:
            raise DerivedExecutionError()
        input_value = item["input"]
        action = item["action"]
        if task_kind in {"switch", "for", "do", "codexbridge-loop-control"}:
            if action != "execute" or records[1] is None:
                raise DerivedExecutionError()
            replay_task = _planned_input_task(task_name, task_spec, input_value)
        elif action in {"reuse", "skip_candidate"}:
            post = records[1]
            if post is None:
                raise DerivedExecutionError()
            output = item.get("output")
            if (
                type(output) is not dict
                or output.get("present") is not True
                or "value" not in output
            ):
                raise DerivedExecutionError()
            if _has_restorable_variable_mutation(task_spec, post):
                replay_task = _variable_mutation_task(
                    task_name,
                    task_spec,
                    input_value,
                    output_override=output["value"],
                )
            else:
                replay_task = _pinned_output_task(
                    task_name, task_spec, input_value, output["value"]
                )
        elif action == "execute":
            if _operation == "call" and task_spec.get("call") != "codexbridge-variable":
                raise DerivedExecutionError()
            replay_task = _planned_input_task(task_name, task_spec, input_value)
        else:
            raise DerivedExecutionError()
        add(item["identity"], replay_task[task_name])

    last_identity = _identity_from_json(execution["plan"]["items"][-1]["identity"])
    end = (
        last_identity.node_pointer,
        last_identity.scope,
        last_identity.iteration_vector,
        last_identity.ordinal,
    )
    return overlay, end


def project_derived_definition(
    definition: dict[str, Any],
    execution: Json,
    source_records: Mapping[
        str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord | None]
    ],
) -> tuple[Json, dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord]]]:
    """Keep the original node pointers while replacing out-of-range work with saved outputs."""
    validate_derived_execution(execution)
    tasks = definition.get("do")
    plan = execution["plan"]
    items = plan.get("items")
    if type(tasks) is not list or type(items) is not list or not items:
        raise DerivedExecutionError()
    plan_by_index: dict[int, Json] = {}
    for item in items:
        identity = _identity_from_json(item["identity"])
        index = _root_task_index(identity)
        if index is None or index >= len(tasks) or index in plan_by_index:
            raise DerivedExecutionError()
        plan_by_index[index] = item
    selected_indices = sorted(plan_by_index)
    start, end = selected_indices[0], selected_indices[-1]
    if selected_indices != list(range(start, end + 1)):
        raise DerivedExecutionError()
    prefix_by_index = {
        int(reference["node_index"]): reference for reference in execution["replay_prefix"]
    }
    if sorted(prefix_by_index) != list(range(start)):
        raise DerivedExecutionError()

    projected_tasks: list[Json] = []
    expected_replays: dict[str, tuple[ExecutionCheckpointRecord, ExecutionCheckpointRecord]] = {}
    for index, entry in enumerate(tasks[: end + 1]):
        if type(entry) is not dict or len(entry) != 1:
            raise DerivedExecutionError()
        task_name, task_spec = next(iter(entry.items()))
        if type(task_name) is not str or type(task_spec) is not dict:
            raise DerivedExecutionError()
        pointer = f"/do/{index}/{_escape_pointer(task_name)}"
        if index < start:
            reference = prefix_by_index[index]
            if reference.get("identity", {}).get("node_pointer") != pointer:
                raise DerivedExecutionError()
            records = source_records.get(pointer)
            if records is None:
                raise DerivedExecutionError()
            pre, post = records
            if (
                pre.checkpoint_sha256 != reference.get("pre_checkpoint_sha256")
                or post is None
                or post.checkpoint_sha256 != reference.get("post_checkpoint_sha256")
            ):
                raise DerivedExecutionError()
            projected_tasks.append(_replay_task(task_name, task_spec, pre, post))
            expected_replays[pointer] = (pre, post)
            continue

        item = plan_by_index[index]
        if item["identity"].get("node_pointer") != pointer:
            raise DerivedExecutionError()
        action = item.get("action")
        input_value = item.get("input")
        if type(input_value) is not dict or input_value.get("status") != "planned":
            raise DerivedExecutionError()
        records = source_records.get(pointer)
        if records is None:
            raise DerivedExecutionError()
        source_post = records[1]
        recorded_mutation = (
            _has_restorable_variable_mutation(task_spec, source_post)
            if source_post is not None
            else False
        )
        if action in {"reuse", "skip_candidate"}:
            output = item.get("output")
            if (
                type(output) is not dict
                or output.get("present") is not True
                or "value" not in output
            ):
                raise DerivedExecutionError()
            if recorded_mutation:
                projected_tasks.append(
                    _variable_mutation_task(
                        task_name,
                        task_spec,
                        input_value,
                        output_override=output["value"],
                    )
                )
            else:
                projected_tasks.append(
                    _pinned_output_task(task_name, task_spec, input_value, output["value"])
                )
        elif action == "execute":
            if recorded_mutation:
                raise DerivedExecutionError()
            projected_tasks.append(_planned_input_task(task_name, task_spec, input_value))
        else:
            raise DerivedExecutionError()

    projected = copy.deepcopy(definition)
    projected["do"] = projected_tasks
    projected.pop("output", None)
    return projected, expected_replays


def _replay_task(
    task_name: str,
    task_spec: dict[str, Any],
    pre: ExecutionCheckpointRecord,
    post: ExecutionCheckpointRecord,
) -> Json:
    if (
        pre.effective_input is None
        or not pre.effective_input.present
        or post.effective_output is None
        or not post.effective_output.present
        or not post.variables.present
        or not pre.variables.present
    ):
        raise DerivedExecutionError()
    state = post.control.state if type(post.control.state) is dict else {}
    branch = state.get("branch")
    if branch not in {"continue", "exit"} and type(branch) is not str:
        raise DerivedExecutionError()
    if branch != task_spec.get("then", "continue"):
        raise DerivedExecutionError()
    if _has_restorable_variable_mutation(task_spec, post):
        return _variable_mutation_task(
            task_name,
            task_spec,
            {"source": "inherited", "present": True, "value": pre.effective_input.value},
        )
    return _pinned_output_task(
        task_name,
        task_spec,
        {"source": "inherited", "present": True, "value": pre.effective_input.value},
        post.effective_output.value,
    )


def _has_restorable_variable_mutation(
    task_spec: Json,
    post: ExecutionCheckpointRecord,
) -> bool:
    if not post.variables.present or type(post.variables.value) is not dict:
        raise DerivedExecutionError()
    variables = post.variables.value
    has_mutation = "durable_mutation" in variables
    is_variable_call = task_spec.get("call") == "codexbridge-variable"
    if has_mutation != is_variable_call:
        raise DerivedExecutionError()
    if not has_mutation:
        return False
    mutation = variables["durable_mutation"]
    if (
        type(mutation) is not dict
        or set(mutation)
        != {
            "execution_key",
            "declaration_id",
            "operation",
            "evaluated_arguments_sha256",
            "after",
        }
        or type(mutation.get("execution_key")) is not str
        or _MUTATION_KEY.fullmatch(mutation["execution_key"]) is None
        or type(mutation.get("declaration_id")) is not str
        or not mutation["declaration_id"]
        or type(mutation.get("operation")) is not str
        or not mutation["operation"]
        or not _is_sha256(mutation.get("evaluated_arguments_sha256"))
        or type(mutation.get("after")) is not dict
        or type(mutation["after"].get("present")) is not bool
        or (mutation["after"]["present"] and "value" not in mutation["after"])
        or (not mutation["after"]["present"] and "value" in mutation["after"])
    ):
        raise DerivedExecutionError()
    return True


def _variable_mutation_task(
    task_name: str,
    source_spec: Json,
    input_value: Json,
    *,
    output_override: Any = _NO_OUTPUT_OVERRIDE,
) -> Json:
    if source_spec.get("call") != "codexbridge-variable":
        raise DerivedExecutionError()
    spec = copy.deepcopy(source_spec)
    _apply_input_override(spec, input_value)
    if output_override is not _NO_OUTPUT_OVERRIDE:
        spec["output"] = {"as": "${" + canonical_json(output_override) + "}"}
    return {task_name: spec}


def _pinned_output_task(
    task_name: str,
    source_spec: dict[str, Any],
    input_value: Json,
    output: Any,
) -> Json:
    spec: Json = {"set": "${" + canonical_json(output) + "}"}
    _apply_input_override(spec, input_value)
    if "export" in source_spec:
        spec["export"] = copy.deepcopy(source_spec["export"])
    if "then" in source_spec:
        spec["then"] = source_spec["then"]
    return {task_name: spec}


def _planned_input_task(task_name: str, source_spec: Json, input_value: Json) -> Json:
    spec = copy.deepcopy(source_spec)
    _apply_input_override(spec, input_value)
    return {task_name: spec}


def _apply_input_override(task_spec: Json, input_value: Json) -> None:
    source = input_value.get("source")
    if source in {"explicit", "PIN", "inherited"}:
        if input_value.get("present") is not True or "value" not in input_value:
            raise DerivedExecutionError()
        task_spec["input"] = {"from": "${" + canonical_json(input_value["value"]) + "}"}


def _all_invocations(
    inspector: DataInspector, target: InspectionTarget
) -> list[NodeInvocationIdentity]:
    result: list[NodeInvocationIdentity] = []
    offset = 0
    while True:
        page = inspector.list_invocations(target, limit=1000, offset=offset)
        result.extend(page)
        if len(page) < 1000:
            return result
        offset += len(page)


def _find_identity(
    identities: list[NodeInvocationIdentity], expected: NodeInvocationIdentity
) -> int | None:
    try:
        return identities.index(expected)
    except ValueError:
        return None


def _identity_from_json(value: object) -> NodeInvocationIdentity:
    if type(value) is not dict:
        raise DerivedExecutionError()
    try:
        identity = NodeInvocationIdentity(
            execution_id=value["execution_id"],
            definition_id=value["definition_id"],
            definition_revision=value["definition_revision"],
            node_pointer=value["node_pointer"],
            iteration_vector=tuple(value["iteration_vector"]),
            invocation_id=value["invocation_id"],
            ordinal=value["ordinal"],
            scope=value["scope"],
        )
    except (KeyError, TypeError, ValueError):
        raise DerivedExecutionError() from None
    if (
        type(identity.execution_id) is not str
        or type(identity.definition_id) is not str
        or type(identity.definition_revision) is not int
        or type(identity.node_pointer) is not str
        or any(type(index) is not int or index < 0 for index in identity.iteration_vector)
        or type(identity.invocation_id) is not str
        or type(identity.ordinal) is not int
        or type(identity.scope) is not str
    ):
        raise DerivedExecutionError()
    return identity


def _identity_json(identity: NodeInvocationIdentity) -> Json:
    return {
        "execution_id": identity.execution_id,
        "definition_id": identity.definition_id,
        "definition_revision": identity.definition_revision,
        "node_pointer": identity.node_pointer,
        "iteration_vector": list(identity.iteration_vector),
        "invocation_id": identity.invocation_id,
        "ordinal": identity.ordinal,
        "scope": identity.scope,
    }


def _identity_key(identity: NodeInvocationIdentity) -> str:
    return sha256_json(_identity_json(identity))


def _definition_task_specs(definition: Json) -> dict[str, Json]:
    result: dict[str, Json] = {}

    def walk(tasks: object, scope_pointer: str) -> None:
        if type(tasks) is not list:
            return
        for index, entry in enumerate(tasks):
            if type(entry) is not dict or len(entry) != 1:
                continue
            task_name, task_spec = next(iter(entry.items()))
            if type(task_name) is not str or type(task_spec) is not dict:
                continue
            pointer = f"{scope_pointer}/{index}/{_escape_pointer(task_name)}"
            result[pointer] = task_spec
            if _task_kind(task_spec) in {"do", "for"}:
                walk(task_spec.get("do"), f"{pointer}/do")

    walk(definition.get("do"), "/do")
    return result


def _task_kind(task: Json) -> str:
    called = task.get("call")
    if type(called) is str:
        return called
    for key in ("switch", "for", "do", "set"):
        if key in task:
            return key
    return "unknown"


def _verified_next_identity(
    inspector: DataInspector,
    target: InspectionTarget,
    identities: list[NodeInvocationIdentity],
    index: int,
    call_paths: Mapping[NodeInvocationIdentity, list[Any]],
    call_path_for: Callable[[NodeInvocationIdentity], list[Any]] | None = None,
) -> bool:
    identity = identities[index]
    call_path = call_paths.get(identity)
    if call_path is None:
        return False
    try:
        _, _, post = inspector.inspect_records(target, identity)
    except Exception:
        return False
    if (
        post is None
        or post.next_position is None
        or not post.next_position.present
        or not post.control.present
        or type(post.control.state) is not dict
    ):
        return False
    next_position = post.next_position.value
    state = post.control.state
    if (
        type(next_position) is not dict
        or state.get("scope") != identity.scope
        or state.get("node_pointer") != identity.node_pointer
        or state.get("task_ordinal") != identity.ordinal
        or state.get("next_position") != next_position
    ):
        return False
    following = None
    for candidate in identities[index + 1 :]:
        if (
            candidate.scope != identity.scope
            or candidate.iteration_vector != identity.iteration_vector
            or candidate.execution_id != identity.execution_id
            or candidate.definition_id != identity.definition_id
            or candidate.definition_revision != identity.definition_revision
        ):
            continue
        candidate_path = call_paths.get(candidate)
        if candidate_path is None and call_path_for is not None:
            try:
                resolved_path = call_path_for(candidate)
            except Exception:
                continue
            if type(resolved_path) is not list:
                continue
            candidate_path = resolved_path
        if candidate_path == call_path:
            following = candidate
            break
    if following is None:
        return next_position.get("scope_terminal") is True
    return (
        next_position.get("scope_terminal") is False
        and next_position.get("node_pointer") == following.node_pointer
    )


def _root_task_index(identity: NodeInvocationIdentity) -> int | None:
    if identity.scope != "do" or identity.iteration_vector:
        return None
    match = _ROOT_POINTER.fullmatch(identity.node_pointer)
    return int(match.group(1)) if match is not None else None


def _identity_pointer_for_index(index: int, identities: list[NodeInvocationIdentity]) -> str | None:
    for identity in identities:
        if _root_task_index(identity) == index:
            return identity.node_pointer
    return None


def _escape_pointer(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _is_sha256(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _resolve_terminal_output_pin_frontier(
    plan: Json,
    inspector: DataInspector,
    target: InspectionTarget,
) -> Json:
    if type(plan) is not dict or plan.get("dynamic") is not True:
        return plan
    items = plan.get("items")
    frontier = plan.get("dynamic_frontier")
    unresolved = plan.get("unresolved")
    if (
        type(items) is not list
        or not items
        or type(frontier) is not dict
        or type(unresolved) is not list
        or len(unresolved) != 1
    ):
        return plan
    last = items[-1]
    if type(last) is not dict or type(last.get("identity")) is not dict:
        return plan
    pointer = last["identity"].get("node_pointer")
    pin = last.get("output")
    evidence = last.get("state_evidence")
    unresolved_item = unresolved[0]
    if (
        type(pointer) is not str
        or frontier.get("node_pointer") != pointer
        or frontier.get("position") != last.get("position")
        or last.get("position") != len(items)
        or frontier.get("reason") != "upstream_value_overridden"
        or type(pin) is not dict
        or pin.get("source") != "PIN"
        or pin.get("present") is not True
        or "value" not in pin
        or last.get("action") != "skip_candidate"
        or type(evidence) is not dict
        or evidence.get("sufficient") is not True
        or type(unresolved_item) is not dict
        or unresolved_item.get("node_pointer") != pointer
        or unresolved_item.get("position") != last.get("position")
        or unresolved_item.get("reason") != frontier.get("reason")
        or unresolved_item.get("retryable") is not False
    ):
        return plan
    try:
        source_pre = inspector.inspect_records(target, _identity_from_json(last["identity"]))[1]
    except DerivedExecutionError:
        return plan
    planned_input = last.get("input")
    if (
        type(planned_input) is not dict
        or planned_input.get("status") != "planned"
        or type(planned_input.get("present")) is not bool
        or source_pre.effective_input is None
        or planned_input["present"] != source_pre.effective_input.present
        or (
            planned_input["present"]
            and canonical_json(planned_input.get("value"))
            != canonical_json(source_pre.effective_input.value)
        )
        or (not planned_input["present"] and "value" in planned_input)
    ):
        return plan
    resolved = copy.deepcopy(plan)
    resolved["resolved_frontier"] = {
        "reason": "terminal_output_pin",
        "position": last["position"],
        "node_pointer": pointer,
        "planner_frontier": copy.deepcopy(frontier),
    }
    resolved["dynamic"] = False
    resolved["dynamic_frontier"] = None
    resolved["unresolved"] = []
    return resolved


def _valid_terminal_output_pin_frontier(value: object, items: object) -> bool:
    if (
        type(value) is not dict
        or set(value) != {"reason", "position", "node_pointer", "planner_frontier"}
        or value.get("reason") != "terminal_output_pin"
        or type(value.get("position")) is not int
        or type(value.get("node_pointer")) is not str
        or type(value.get("planner_frontier")) is not dict
        or type(items) is not list
        or not items
    ):
        return False
    frontier = value["planner_frontier"]
    last = items[-1]
    if type(last) is not dict or type(last.get("identity")) is not dict:
        return False
    output = last.get("output")
    evidence = last.get("state_evidence")
    return (
        value["position"] == len(items)
        and value["position"] == last.get("position")
        and value["node_pointer"] == last["identity"].get("node_pointer")
        and type(frontier) is dict
        and frontier.get("position") == value["position"]
        and frontier.get("node_pointer") == value["node_pointer"]
        and frontier.get("reason") == "upstream_value_overridden"
        and type(output) is dict
        and output.get("source") == "PIN"
        and output.get("present") is True
        and "value" in output
        and last.get("action") == "skip_candidate"
        and type(evidence) is dict
        and evidence.get("sufficient") is True
        and type(last.get("task_kind")) is str
        and last.get("task_kind") not in {"switch", "for", "do", "codexbridge-workflow"}
    )


def _verified_state_evidence(value: object, post_checkpoint_sha256: object) -> bool:
    if (
        type(value) is not dict
        or value.get("sufficient") is not True
        or value.get("checkpoint_sha256") != post_checkpoint_sha256
        or type(value.get("evidence_count")) is not int
        or value["evidence_count"] < 0
        or type(value.get("checks")) is not dict
    ):
        return False
    checks = value["checks"]
    return (
        all(
            type(checks.get(name)) is dict and checks[name].get("status") == "verified"
            for name in ("output", "origin", "variables", "control")
        )
        and type(checks.get("side_effect")) is dict
        and checks["side_effect"].get("status") in {"verified", "not_required"}
    )
