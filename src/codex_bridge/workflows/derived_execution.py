"""Fixed partial Workflow plans and their strict-run projection."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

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
        if index is None or _root_task_index(identity) is None:
            raise DerivedExecutionError()
        selected_indices.append(index)
        selected_identities.append(identity)
    if selected_indices != sorted(selected_indices):
        raise DerivedExecutionError()

    root_indices: list[int] = []
    for identity in selected_identities:
        root_index = _root_task_index(identity)
        if root_index is None:
            raise DerivedExecutionError()
        root_indices.append(root_index)
    if root_indices != list(range(root_indices[0], root_indices[-1] + 1)):
        raise DerivedExecutionError()
    if selected_indices != sorted(selected_indices):
        raise DerivedExecutionError()

    root_by_index: dict[int, NodeInvocationIdentity] = {}
    for identity in all_invocations:
        root_index = _root_task_index(identity)
        if root_index is None:
            continue
        if root_index in root_by_index:
            raise DerivedExecutionError()
        root_by_index[root_index] = identity

    selected_root_index = _root_task_index(selected)
    if selected_root_index is None or selected_root_index not in root_by_index:
        raise DerivedExecutionError()
    root_indices_in_source = sorted(root_by_index)
    if plan["mode"] == "single" and root_indices != [selected_root_index]:
        raise DerivedExecutionError()
    if plan["mode"] == "to" and root_indices != list(range(selected_root_index + 1)):
        raise DerivedExecutionError()
    if (
        plan["mode"] == "from"
        and root_indices
        != root_indices_in_source[root_indices_in_source.index(selected_root_index) :]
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
        if (
            resume_position is None
            or not resume_position.present
            or selected_root_index + 1 != root_indices[0]
            or type(resume_position.value) is not dict
            or resume_position.value.get("scope_terminal") is not False
            or resume_position.value.get("node_pointer") != selected_identities[0].node_pointer
        ):
            raise DerivedExecutionError()
    plan_target = plan["target"]
    if (
        plan_target.get("run_id") != target.run_id
        or plan_target.get("workflow_id") != target.workflow_id
        or plan_target.get("execution_id") != target.execution_id
    ):
        raise DerivedExecutionError()

    prefix_identities: list[NodeInvocationIdentity] = []
    start_index = root_indices[0]
    for root_index in range(start_index):
        prefix_identity = root_by_index.get(root_index)
        if prefix_identity is None:
            raise DerivedExecutionError()
        prefix_identities.append(prefix_identity)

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
        source_records[identity.node_pointer] = (pre, post)
        return pre, post

    prefix_refs: list[Json] = []
    for index, identity in enumerate(prefix_identities):
        pre, post = add_reference(identity, role="replay_prefix", require_post=True)
        assert post is not None
        assert post.next_position is not None
        state = post.control.state if type(post.control.state) is dict else {}
        next_position = post.next_position.value
        expected_next = _identity_pointer_for_index(root_indices[0], all_invocations)
        if index + 1 < len(prefix_identities):
            next_index = _root_task_index(prefix_identities[index + 1])
            if next_index is None:
                raise DerivedExecutionError()
            expected_next = _identity_pointer_for_index(next_index, all_invocations)
        if (
            state.get("branch") != "continue"
            or type(next_position) is not dict
            or next_position.get("scope_terminal") is not False
            or next_position.get("node_pointer") != expected_next
        ):
            raise DerivedExecutionError()
        prefix_refs.append(
            {
                "identity": _identity_json(identity),
                "node_index": _root_task_index(identity),
                "pre_checkpoint_sha256": pre.checkpoint_sha256,
                "post_checkpoint_sha256": post.checkpoint_sha256,
            }
        )

    for item, identity in zip(plan["items"], selected_identities, strict=True):
        action = item.get("action")
        input_value = item.get("input")
        if type(input_value) is not dict or input_value.get("status") != "planned":
            raise DerivedExecutionError()
        if action not in {"execute", "reuse", "skip_candidate"}:
            raise DerivedExecutionError()
        if item.get("task_kind") in {"switch", "for", "do", "codexbridge-workflow"}:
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
        add_reference(
            identity,
            role="planned",
            require_post=action in {"reuse", "skip_candidate"},
        )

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
        "schema_version": 1,
        "source": source,
        "mode": plan["mode"],
        "plan": plan,
        "replay_prefix": prefix_refs,
        "source_checkpoints": list(source_refs.values()),
    }
    result = {**body, "plan_digest": sha256_json(body)}
    validate_derived_execution(result)
    if definition is not None:
        project_derived_definition(definition, result, source_records)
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
    if value.get("schema_version") != 1 or value.get("mode") not in _SUPPORTED_MODES:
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
    for reference in value["source_checkpoints"]:
        if type(reference) is not dict or set(reference) != {
            "identity",
            "node_index",
            "role",
            "roles",
            "pre_checkpoint_sha256",
            "post_checkpoint_sha256",
        }:
            raise DerivedExecutionError()
        identity = _identity_from_json(reference["identity"])
        index = _root_task_index(identity)
        if (
            index is None
            or reference.get("node_index") != index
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
            or identity.node_pointer in references
        ):
            raise DerivedExecutionError()
        references[identity.node_pointer] = reference
    plan_indices: list[int] = []
    for item in plan["items"]:
        if type(item) is not dict:
            raise DerivedExecutionError()
        identity = _identity_from_json(item.get("identity"))
        index = _root_task_index(identity)
        input_value = item.get("input")
        action = item.get("action")
        if (
            index is None
            or identity.execution_id != source["execution_id"]
            or identity.definition_id != source["definition_id"]
            or identity.definition_revision != source["definition_revision"]
            or identity.node_pointer not in references
            or "planned" not in references[identity.node_pointer]["roles"]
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
                or references[identity.node_pointer].get("post_checkpoint_sha256") is None
            ):
                raise DerivedExecutionError()
        if action == "skip_candidate" or (action == "reuse" and item.get("task_kind") != "set"):
            evidence = item.get("state_evidence")
            if not _verified_state_evidence(
                evidence,
                references[identity.node_pointer].get("post_checkpoint_sha256"),
            ):
                raise DerivedExecutionError()
        plan_indices.append(index)
    if plan_indices != list(range(plan_indices[0], plan_indices[-1] + 1)):
        raise DerivedExecutionError()
    for reference in value["replay_prefix"]:
        if type(reference) is not dict or set(reference) != {
            "identity",
            "node_index",
            "pre_checkpoint_sha256",
            "post_checkpoint_sha256",
        }:
            raise DerivedExecutionError()
        identity = _identity_from_json(reference["identity"])
        saved = references.get(identity.node_pointer)
        if (
            saved is None
            or "replay_prefix" not in saved["roles"]
            or reference["node_index"] != saved["node_index"]
            or reference["pre_checkpoint_sha256"] != saved["pre_checkpoint_sha256"]
            or reference["post_checkpoint_sha256"] != saved["post_checkpoint_sha256"]
            or not _is_sha256(reference.get("post_checkpoint_sha256"))
        ):
            raise DerivedExecutionError()
    selected_reference = references.get(target["identity"].get("node_pointer"))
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
    if state.get("branch") != "continue":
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
    spec: Json = {"set": canonical_json(output)}
    _apply_input_override(spec, input_value)
    if "export" in source_spec:
        spec["export"] = copy.deepcopy(source_spec["export"])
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
