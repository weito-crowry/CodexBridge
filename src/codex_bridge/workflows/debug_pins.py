"""Addresses and value validation shared by saved debug profiles and execution plans."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from .agent_contracts import AgentResult
from .contracts import (
    canonical_json,
    parse_strict_json,
    sha256_json,
    validate_json_value_schema,
    validate_output,
)
from .d6_child_ledger_v2 import ChildInvocationLedgerV2
from .d6_reservation import D6RootReservationCoordinator
from .data_inspector import CheckpointSource, DataInspector, InspectionTarget
from .execution_checkpoints import ExecutionCheckpointRunBinding, NodeInvocationIdentity
from .strict_definitions import StrictDefinitionRevision, StrictWorkflowDefinitionStore

Json = dict[str, Any]


class InvalidPin(ValueError):
    def __init__(self) -> None:
        super().__init__("Invalid debug pin or incompatible definition revision.")


def source_json(source: CheckpointSource) -> Json:
    data = asdict(source)
    data["invocation"]["iteration_vector"] = list(source.invocation.iteration_vector)
    return data


def parse_invocation(data: Json) -> NodeInvocationIdentity:
    if type(data.get("iteration_vector")) is not list:
        raise InvalidPin()
    return NodeInvocationIdentity(**{**data, "iteration_vector": tuple(data["iteration_vector"])})


def parse_source(data: Json) -> CheckpointSource:
    result = CheckpointSource(
        InspectionTarget(**data["target"]),
        ExecutionCheckpointRunBinding(**data["binding"]),
        parse_invocation(data["invocation"]),
        data["kind"],
        data["checkpoint_sha256"],
    )
    if canonical_json(source_json(result)) != canonical_json(data):
        raise InvalidPin()
    return result


def _task(definition: StrictDefinitionRevision, pointer: str) -> Json:
    """Follow actual task lists only, including escaped task names."""
    if not isinstance(pointer, str):
        raise InvalidPin()
    parts = pointer.split("/")
    if parts[0] or len(parts) < 4 or len(parts) % 3 != 1:
        raise InvalidPin()
    task = definition.definition
    for index in range(1, len(parts), 3):
        field, pos, name = parts[index : index + 3]
        if field != "do" or not pos.isdecimal() or str(int(pos)) != pos:
            raise InvalidPin()
        tasks = task.get("do")
        if not isinstance(tasks, list) or int(pos) >= len(tasks):
            raise InvalidPin()
        raw, task = next(iter(tasks[int(pos)].items()))
        if raw.replace("~", "~0").replace("/", "~1") != name:
            raise InvalidPin()
    return task


def _check_location(data: Json) -> None:
    vector = data.get("iteration_vector")
    if type(vector) is not list or any(type(x) is not int or x < 0 for x in vector):
        raise InvalidPin()


def _resolve(
    definitions: StrictWorkflowDefinitionStore, root: StrictDefinitionRevision, address: Json
) -> tuple[StrictDefinitionRevision, Json, str]:
    if (
        set(address) != {"calls", "node_pointer", "iteration_vector", "scope", "ordinal", "kind"}
        or address["kind"] not in ("PRE", "POST")
        or type(address["calls"]) is not list
        or not isinstance(address["scope"], str)
        or not address["scope"]
        or type(address["ordinal"]) is not int
        or address["ordinal"] < 0
    ):
        raise InvalidPin()
    _check_location(address)
    current = root
    path = []
    for call in address["calls"]:
        if set(call) != {"node_pointer", "iteration_vector"}:
            raise InvalidPin()
        _check_location(call)
        task = _task(current, call["node_pointer"])
        if task.get("call") != "codexbridge-workflow":
            raise InvalidPin()
        args = task["with"]
        current = definitions.get_d6_exact(args["definition_id"], args["revision"])
        path.append(
            [current.definition_id, current.contract_sha256, task.get("input"), args.get("input")]
        )
    node = _task(current, address["node_pointer"])
    # Exclude display metadata and continuation. Preserve the effective I/O contract.
    action = {k: v for k, v in node.items() if k not in ("metadata", "then", "export")}
    signature = sha256_json([path, action, node.get("metadata", {}).get("codexbridge-loop")])
    return current, node, signature


def _validate_value(
    definitions: StrictWorkflowDefinitionStore, task: Json, kind: str, value: Any, schema: Any
) -> str:
    canonical_json(value)
    io = task.get("input" if kind == "PRE" else "output", {})
    inline = io.get("schema", {}).get("document")
    if inline is not None:
        validate_json_value_schema(inline, value)
    if schema is not None:
        validate_json_value_schema(schema, value)
    if kind == "POST" and task.get("call") == "codexbridge-agent" and "as" not in io:
        result = AgentResult.from_dict(value)
        response = task["with"].get("response") or {}
        if result.status == "SUCCEEDED" and "schema" in response:
            validate_json_value_schema(response["schema"], value["data"])
        return "agent_result"
    if kind == "POST" and task.get("call") == "codexbridge-workflow" and "as" not in io:
        args = task["with"]
        child = definitions.get_d6_exact(args["definition_id"], args["revision"])
        if child.contract is None:
            raise InvalidPin()
        validate_output(child.contract, value)
        return "child_output"
    return "schema" if inline is not None or schema is not None else "json"


class DebugPins:
    def __init__(self, state_root: Path, allowed_roots: tuple[str, ...]) -> None:
        self._root = state_root
        self._allowed = allowed_roots
        self._definitions = StrictWorkflowDefinitionStore(state_root)
        self._inspector = DataInspector(state_root, allowed_roots)

    def address(
        self, source: CheckpointSource, root: StrictDefinitionRevision | None = None
    ) -> Json:
        target = source.target
        calls: list[Json] = []
        if target.execution_id != target.run_id:
            reserved = D6RootReservationCoordinator(self._root, self._allowed).verify_reserved_d6(
                target.run_id, historical_readonly=True
            )
            manifest = reserved.context.manifest
            if root is not None and (
                manifest.definition_id,
                manifest.definition_revision,
                manifest.binding_digest,
            ) != (root.definition_id, root.revision, root.binding_digest):
                raise InvalidPin()
            ledger = ChildInvocationLedgerV2(reserved.run_directory, reserved.context)
            execution = target.execution_id
            while execution != target.run_id:
                child = ledger.find_child_by_execution_id(execution)
                if child is None:
                    raise InvalidPin()
                calls.append(
                    {
                        "node_pointer": child.node_pointer,
                        "iteration_vector": list(child.iteration_vector),
                    }
                )
                execution = child.parent_execution_id
        invocation = source.invocation
        address = {
            "calls": list(reversed(calls)),
            "node_pointer": invocation.node_pointer,
            "iteration_vector": list(invocation.iteration_vector),
            "scope": invocation.scope,
            "ordinal": invocation.ordinal,
            "kind": source.kind,
        }
        return address

    def resolve_address(
        self, root: StrictDefinitionRevision, address: Json
    ) -> tuple[StrictDefinitionRevision, Json, str]:
        """Resolve one exact profile address through its pinned child revisions."""
        return _resolve(self._definitions, root, address)

    def validate_pin(self, root: StrictDefinitionRevision, pin: Json) -> Json:
        """Recheck a stored pin against its exact definition and value contract."""
        checked = parse_strict_json(canonical_json(pin))
        if type(checked) is not dict:
            raise InvalidPin()
        self._validate(root, checked)
        if canonical_json(checked) != canonical_json(pin):
            raise InvalidPin()
        return checked

    def validate_value(self, root: StrictDefinitionRevision, address: Json, value: Any) -> str:
        """Validate an explicit input using the selected node's current exact contract."""
        owner, node, _ = self.resolve_address(root, address)
        if owner.definition_id != root.definition_id and not owner.is_strict:
            raise InvalidPin()
        return _validate_value(self._definitions, node, address["kind"], value, None)

    def _historical(self, source: CheckpointSource, root: StrictDefinitionRevision) -> Json:
        phase = self._inspector.read_source(source)
        invocation = source.invocation
        address = self.address(source, root)
        owner, _, _ = _resolve(self._definitions, root, address)
        if (owner.definition_id, owner.revision, owner.binding_digest) != (
            invocation.definition_id,
            invocation.definition_revision,
            source.binding.binding_digest,
        ):
            raise InvalidPin()
        return {
            "address": address,
            "value": phase.value.value,
            "origin": "IMPORTED",
            "source": source_json(source),
            "source_origin": phase.origin,
        }

    def _validate(self, root: StrictDefinitionRevision, pin: Json) -> None:
        address = pin["address"]
        owner, node, signature = _resolve(self._definitions, root, address)
        if pin.get("signature", signature) != signature:
            raise InvalidPin()
        pin.update(
            signature=signature,
            definition_id=owner.definition_id,
            definition_revision=owner.revision,
            binding_digest=owner.binding_digest,
            value_sha256=sha256_json(pin["value"]),
            validation=_validate_value(
                self._definitions, node, address["kind"], pin["value"], pin.get("value_schema")
            ),
        )

    def apply(self, previous: Json | None, definition_id: str, revision: int, change: Json) -> Json:
        root = self._definitions.get_d6_exact(definition_id, revision)
        pins = {} if previous is None else previous["pins"]
        action = change.get("action")
        if action == "migrate":
            if previous is None or set(change) != {"action"}:
                raise InvalidPin()
            for pin in pins.values():
                self._validate(root, pin)
        else:
            if previous is not None and (
                previous["definition_revision"] != revision
                or previous["binding_digest"] != root.binding_digest
            ):
                raise InvalidPin()
            if action in ("edit", "remove"):
                key = change["key"]
                if key not in pins:
                    raise InvalidPin()
                if action == "remove":
                    if set(change) != {"action", "key"}:
                        raise InvalidPin()
                    del pins[key]
                else:
                    if set(change) != {"action", "key", "value"}:
                        raise InvalidPin()
                    pins[key].update(value=change["value"], origin="EDITED")
                    self._validate(root, pins[key])
            else:
                if action == "import" and set(change) <= {
                    "action",
                    "source",
                    "value_schema",
                    "value",
                }:
                    pin = self._historical(parse_source(change["source"]), root)
                    if "value" in change:
                        pin.update(value=change["value"], origin="EDITED")
                elif action == "pin" and set(change) <= {
                    "action",
                    "address",
                    "value",
                    "value_schema",
                }:
                    pin = {
                        "address": change["address"],
                        "value": change["value"],
                        "origin": "MANUAL",
                    }
                else:
                    raise InvalidPin()
                pin["value_schema"] = change.get("value_schema")
                self._validate(root, pin)
                pins[sha256_json(pin["address"])] = pin
        return {
            "definition_id": definition_id,
            "definition_revision": revision,
            "binding_digest": root.binding_digest,
            "pins": pins,
        }
