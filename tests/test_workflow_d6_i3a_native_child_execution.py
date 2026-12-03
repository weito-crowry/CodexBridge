from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml

from codex_bridge.workflows.child_workflow_graph import validate_d6_definition
from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    canonical_json,
    compile_contract,
    sha256_json,
)
from codex_bridge.workflows.d6_child_bindings import (
    D6RootReservationAnchorV1,
    create_d6_root_manifest_v3,
    verify_d6_root_context,
)
from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
from codex_bridge.workflows.d6_child_preparation import D6ChildWorkflowPreparer
from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot
from codex_bridge.workflows.d6_native_executor import (
    D6NativeExecutionError,
    _verify_child_result,
)
from codex_bridge.workflows.d6_tree_projection import (
    D6RootWorkerObservationV1,
    project_d6_tree_status,
)
from codex_bridge.workflows.strict_definitions import (
    StrictDefinitionRevision,
    _contract_binding,
    _strict_etag,
)
from codex_bridge.workflows.strict_manifest import (
    StrictWorkflowManifestV2,
    strict_request_digest_v2,
)
from codex_bridge.workflows.strict_variables import (
    StrictWorkflowRunBindingInput,
    StrictWorkflowVariableStore,
)

ROOT_NAME = "i3a-root"
CHILD_NAME = "i3a-child"
GRANDCHILD_NAME = "i3a-grandchild"


def _definition(name: str, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": name,
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": tasks,
    }


def _preserve_variable_task_inputs(tasks: list[dict[str, Any]]) -> None:
    for task in tasks:
        spec = next(iter(task.values()))
        if spec.get("call") == "codexbridge-variable":
            spec["output"] = {"as": "${ $input }"}
        nested = spec.get("do")
        if type(nested) is list:
            _preserve_variable_task_inputs(nested)


def _contract(*, kind: str, with_variables: bool = False) -> dict[str, Any]:
    object_schema: dict[str, Any] = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": True,
    }
    result_schema: dict[str, Any]
    variables: list[dict[str, Any]] = []
    if kind == "root":
        object_schema["properties"] = {"items": {"type": "array"}}
        object_schema["required"] = ["items"]
        result_schema = {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {"accepted": {"type": "boolean"}, "seen": {"type": "integer"}},
            "required": ["accepted", "seen"],
            "additionalProperties": False,
        }
        if with_variables:
            variables = [
                {
                    "declaration_id": "count",
                    "name": "count",
                    "owner_scope": "workflow",
                    "value_schema": {"type": "integer"},
                    "sensitivity": "public",
                },
                {
                    "declaration_id": "items",
                    "name": "items",
                    "owner_scope": "workflow",
                    "value_schema": {"type": "array", "items": {"type": "string"}},
                    "sensitivity": "public",
                },
            ]
    else:
        object_schema = {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": {
                "item": {"type": "string"},
                "optional": {"type": "string", "default": "default"},
            },
            "required": ["item"],
            "additionalProperties": False,
        }
        result_properties: dict[str, Any] = {
            "accepted": {"type": "boolean"},
            "item": {"type": "string"},
            "optional": {"type": "string"},
        }
        result_required = ["accepted", "item", "optional"]
        if kind == "child" and with_variables:
            result_properties.update(
                {
                    "count": {"type": "integer"},
                    "value": {"type": "integer"},
                    "local_items": {"type": "array", "items": {"type": "string"}},
                    "grandchild_count": {"type": "integer"},
                    "grandchild_items": {"type": "array", "items": {"type": "string"}},
                }
            )
            result_required.extend(
                ["count", "value", "local_items", "grandchild_count", "grandchild_items"]
            )
        result_schema = {
            "$schema": DRAFT_2020_12,
            "type": "object",
            "properties": result_properties,
            "required": result_required,
            "additionalProperties": False,
        }
        variables = [
            {
                "declaration_id": "local_counter",
                "name": "local_counter",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
                "initial": 0,
            }
        ]
        if with_variables:
            variables.extend(
                [
                    {
                        "declaration_id": "count",
                        "name": "count",
                        "owner_scope": "workflow",
                        "value_schema": {"type": "integer"},
                        "sensitivity": "public",
                    },
                    {
                        "declaration_id": "items",
                        "name": "items",
                        "owner_scope": "workflow",
                        "value_schema": {"type": "array", "items": {"type": "string"}},
                        "sensitivity": "public",
                    },
                ]
            )
    if kind == "grandchild" and with_variables:
        result_properties.update(
            {
                "count": {"type": "integer"},
                "local_items": {"type": "array", "items": {"type": "string"}},
            }
        )
        result_required.extend(["count", "local_items"])
        variables = [
            {
                "declaration_id": "count",
                "name": "count",
                "owner_scope": "workflow",
                "value_schema": {"type": "integer"},
                "sensitivity": "public",
            },
            {
                "declaration_id": "items",
                "name": "items",
                "owner_scope": "workflow",
                "value_schema": {"type": "array", "items": {"type": "string"}},
                "sensitivity": "public",
            },
        ]
    return {
        "contract_version": 1,
        "input_schema": object_schema,
        "output_schema": result_schema,
        "variables": variables,
    }


def _revision(
    definition_id: str,
    definition: dict[str, Any],
    *,
    kind: str,
    invalid_grandchild_output: bool = False,
    with_variables: bool = False,
    contract_raw: dict[str, Any] | None = None,
) -> StrictDefinitionRevision:
    if invalid_grandchild_output and kind == "grandchild":
        definition["do"][0]["result"]["set"]["accepted"] = "yes"
    source_yaml = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    source_sha256 = hashlib.sha256(source_yaml.encode("utf-8")).hexdigest()
    canonical_sha256 = hashlib.sha256(
        (canonical_json(definition) + "\n").encode("utf-8")
    ).hexdigest()
    contract = compile_contract(
        contract_raw
        if contract_raw is not None
        else _contract(kind=kind, with_variables=with_variables)
    )
    contract_sha256, binding_digest = _contract_binding(
        definition_id,
        1,
        source_sha256,
        canonical_sha256,
        1,
        contract,
    )
    created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return StrictDefinitionRevision(
        definition_id=definition_id,
        revision=1,
        source_yaml=source_yaml,
        source_sha256=source_sha256,
        canonical_sha256=canonical_sha256,
        max_live_codex_jobs=1,
        created_at=created_at,
        etag=_strict_etag(
            definition_id,
            1,
            source_sha256,
            canonical_sha256,
            1,
            contract_sha256,
            binding_digest,
        ),
        definition=definition,
        contract=contract,
        contract_json_canonical=contract.contract_json_canonical,
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
    )


def _make_fixture(
    root_directory: Path,
    *,
    root_items: list[Any] | None = None,
    invalid_grandchild_output: bool = False,
    with_variables: bool = False,
    definition_factory: Callable[
        [str, str, str], tuple[dict[str, Any], dict[str, Any], dict[str, Any]]
    ]
    | None = None,
    contract_overrides: dict[str, dict[str, Any]] | None = None,
    root_input_override: dict[str, Any] | None = None,
) -> tuple[str, str, str, str, dict[tuple[str, int], StrictDefinitionRevision]]:
    root_directory.mkdir()
    workspace = root_directory / "workspace"
    workspace.mkdir()
    root_id, child_id, grandchild_id = (str(uuid4()) for _ in range(3))
    root_workflow_id = str(uuid4())
    run_id = f"run-{uuid4().hex}"

    root_tasks = [
        {
            "items_loop": {
                "for": {"in": "${ .items }", "each": "item", "at": "index"},
                "do": [
                    {
                        "invoke_child": {
                            "call": "codexbridge-workflow",
                            "with": {
                                "definition_id": child_id,
                                "revision": 1,
                                "input": {"item": "${ $item }"},
                            },
                        }
                    },
                    {
                        "invoke_child_again": {
                            "call": "codexbridge-workflow",
                            "with": {
                                "definition_id": child_id,
                                "revision": 1,
                                "input": {"item": "${ $item }"},
                            },
                        }
                    },
                ],
            }
        },
        {
            "summarize": {
                "set": {
                    "accepted": '${ all(.[]; .accepted and .optional == "default") }',
                    "seen": "${ length }",
                }
            }
        },
    ]
    child_tasks = [
        {
            "invoke_grandchild": {
                "call": "codexbridge-workflow",
                "with": {
                    "definition_id": grandchild_id,
                    "revision": 1,
                    "input": {"item": "${ .item }"},
                },
            }
        },
        {
            "return_grandchild": {
                "set": {
                    "accepted": "${ .accepted }",
                    "item": "${ .item }",
                    "optional": "${ .optional }",
                }
            }
        },
    ]
    grandchild_tasks = [
        {
            "result": {
                "set": {
                    "accepted": True,
                    "item": "${ .item }",
                    "optional": "${ .optional }",
                }
            }
        }
    ]
    if with_variables:
        root_tasks = [
            {
                "initialize_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "initialize",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "value": 0,
                    },
                }
            },
            {
                "assign_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "assign",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "value": 0,
                    },
                }
            },
            {
                "initialize_items": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "initialize",
                        "declaration_id": "items",
                        "scope": "workflow",
                        "value": [],
                    },
                }
            },
            {
                "items_loop": {
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [
                        {
                            "invoke_child": {
                                "call": "codexbridge-workflow",
                                "with": {
                                    "definition_id": child_id,
                                    "revision": 1,
                                    "input": {"item": "${ $item }"},
                                },
                            }
                        },
                        {
                            "increment_from_child": {
                                "call": "codexbridge-variable",
                                "with": {
                                    "operation": "increment",
                                    "declaration_id": "count",
                                    "scope": "workflow",
                                    "by": 1,
                                },
                            }
                        },
                        {
                            "append_from_child": {
                                "call": "codexbridge-variable",
                                "with": {
                                    "operation": "append",
                                    "declaration_id": "items",
                                    "scope": "workflow",
                                    "value": "${ .item }",
                                },
                            }
                        },
                        {
                            "invoke_child_again": {
                                "call": "codexbridge-workflow",
                                "with": {
                                    "definition_id": child_id,
                                    "revision": 1,
                                    "input": {"item": "${ $item }"},
                                },
                            }
                        },
                        {
                            "increment_from_child_again": {
                                "call": "codexbridge-variable",
                                "with": {
                                    "operation": "increment",
                                    "declaration_id": "count",
                                    "scope": "workflow",
                                    "by": 1,
                                },
                            }
                        },
                        {
                            "append_from_child_again": {
                                "call": "codexbridge-variable",
                                "with": {
                                    "operation": "append",
                                    "declaration_id": "items",
                                    "scope": "workflow",
                                    "value": "${ .item }",
                                },
                            }
                        },
                    ],
                }
            },
            {
                "summarize": {
                    "set": {
                        "accepted": (
                            "${ $cbvars.workflow.count == 4 and "
                            '$cbvars.workflow.items == ["alpha", "alpha", "beta", "beta"] }'
                        ),
                        "seen": "${ $cbvars.workflow.count }",
                    }
                }
            },
        ]
        child_tasks = [
            {
                "initialize_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "initialize",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "value": 0,
                    },
                }
            },
            {
                "assign_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "assign",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "value": 0,
                    },
                }
            },
            {
                "initialize_items": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "initialize",
                        "declaration_id": "items",
                        "scope": "workflow",
                        "value": [],
                    },
                }
            },
            {
                "increment_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "increment",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "by": 1,
                    },
                }
            },
            {
                "append_item": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "append",
                        "declaration_id": "items",
                        "scope": "workflow",
                        "value": "${ .item }",
                    },
                }
            },
            {
                "invoke_grandchild": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": grandchild_id,
                        "revision": 1,
                        "input": {"item": "${ .item }"},
                    },
                }
            },
            {
                "return_grandchild": {
                    "set": {
                        "accepted": "${ .accepted }",
                        "item": "${ .item }",
                        "optional": "${ .optional }",
                        "count": "${ $cbvars.workflow.count }",
                        "value": "${ $cbvars.workflow.count }",
                        "local_items": "${ $cbvars.workflow.items }",
                        "grandchild_count": "${ .count }",
                        "grandchild_items": "${ .local_items }",
                    }
                }
            },
        ]
        grandchild_tasks = [
            {
                "initialize_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "initialize",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "value": 0,
                    },
                }
            },
            {
                "assign_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "assign",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "value": 0,
                    },
                }
            },
            {
                "initialize_items": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "initialize",
                        "declaration_id": "items",
                        "scope": "workflow",
                        "value": [],
                    },
                }
            },
            {
                "increment_count": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "increment",
                        "declaration_id": "count",
                        "scope": "workflow",
                        "by": 1,
                    },
                }
            },
            {
                "append_item": {
                    "call": "codexbridge-variable",
                    "with": {
                        "operation": "append",
                        "declaration_id": "items",
                        "scope": "workflow",
                        "value": "${ .item }",
                    },
                }
            },
            {
                "result": {
                    "set": {
                        "accepted": True,
                        "item": "${ .item }",
                        "optional": "${ .optional }",
                        "count": "${ $cbvars.workflow.count }",
                        "local_items": "${ $cbvars.workflow.items }",
                    }
                }
            },
        ]

    if with_variables:
        for variable_tasks in (root_tasks, child_tasks, grandchild_tasks):
            _preserve_variable_task_inputs(variable_tasks)

    if definition_factory is None:
        root_definition = _definition(ROOT_NAME, root_tasks)
        child_definition = _definition(CHILD_NAME, child_tasks)
        grandchild_definition = _definition(GRANDCHILD_NAME, grandchild_tasks)
    else:
        root_definition, child_definition, grandchild_definition = definition_factory(
            root_id, child_id, grandchild_id
        )
    contracts = contract_overrides or {}
    root_revision = _revision(
        root_id,
        root_definition,
        kind="root",
        with_variables=with_variables,
        contract_raw=contracts.get("root"),
    )
    child_revision = _revision(
        child_id,
        child_definition,
        kind="child",
        with_variables=with_variables,
        contract_raw=contracts.get("child"),
    )
    grandchild_revision = _revision(
        grandchild_id,
        grandchild_definition,
        kind="grandchild",
        invalid_grandchild_output=invalid_grandchild_output,
        with_variables=with_variables,
        contract_raw=contracts.get("grandchild"),
    )
    revisions = {
        (child_id, 1): child_revision,
        (grandchild_id, 1): grandchild_revision,
    }

    def resolver(definition_id: str, revision: int) -> StrictDefinitionRevision:
        return revisions[(definition_id, revision)]

    graph_plan = validate_d6_definition(root_revision, resolver)
    root_input = (
        root_input_override
        if root_input_override is not None
        else {"items": ["alpha", "beta"] if root_items is None else root_items}
    )
    normalized_input_sha256 = sha256_json(root_input)
    workspace_root = str(workspace.resolve())
    request_digest = strict_request_digest_v2(
        workflow=root_revision.definition,
        workspace_root=workspace_root,
        max_live_codex_jobs=1,
        definition_id=root_id,
        definition_revision=1,
        source_sha256=root_revision.source_sha256,
        contract_version=1,
        contract_sha256=root_revision.contract_sha256 or "",
        binding_digest=root_revision.binding_digest or "",
        normalized_input_sha256=normalized_input_sha256,
    )
    base_manifest = StrictWorkflowManifestV2(
        run_format_version=2,
        workflow_id=root_workflow_id,
        run_id=run_id,
        workflow_source="ui-api",
        mode="codex-job-live",
        workspace_root=workspace_root,
        max_live_codex_jobs=1,
        max_tasks=10_000,
        created_at=root_revision.created_at,
        request_digest=request_digest,
        definition_id=root_id,
        definition_revision=1,
        definition_sha256=root_revision.source_sha256,
        source_sha256=root_revision.source_sha256,
        contract_version=1,
        contract_sha256=root_revision.contract_sha256 or "",
        binding_digest=root_revision.binding_digest or "",
        input_sha256=hashlib.sha256(canonical_json(root_input).encode("utf-8")).hexdigest(),
        normalized_input_sha256=normalized_input_sha256,
        variable_store_filename="variables.sqlite",
        variable_store_schema_version=1,
    )
    manifest = create_d6_root_manifest_v3(base_manifest, graph_plan, root_revision, resolver)
    anchor = D6RootReservationAnchorV1(
        version=1,
        client_request_id=f"d6-i3a-{uuid4().hex[:16]}",
        workflow_id=manifest.workflow_id,
        run_id=manifest.run_id,
        request_digest=manifest.request_digest,
        definition_id=manifest.definition_id,
        definition_revision=manifest.definition_revision,
        source_sha256=manifest.source_sha256,
        run_format_version=3,
        contract_version=manifest.contract_version,
        contract_sha256=manifest.contract_sha256,
        binding_digest=manifest.binding_digest,
        normalized_input_sha256=manifest.normalized_input_sha256,
        created_at=manifest.created_at,
        graph_sha256=manifest.graph_sha256,
    )
    context = verify_d6_root_context(manifest, anchor, graph_plan, root_revision, resolver)
    snapshot = D6PinnedRevisionSnapshot(root_directory, context)
    snapshot.materialize(
        {
            (revision.definition_id, revision.revision): revision
            for revision in (root_revision, *revisions.values())
        },
        root_input,
    )
    StrictWorkflowVariableStore(root_directory).initialize_new_database(
        StrictWorkflowRunBindingInput(
            run_id=manifest.run_id,
            workflow_id=manifest.workflow_id,
            definition_id=manifest.definition_id,
            definition_revision=manifest.definition_revision,
            contract_sha256=manifest.contract_sha256,
            binding_digest=manifest.binding_digest,
            normalized_input_sha256=manifest.normalized_input_sha256,
            created_at=datetime.fromisoformat(manifest.created_at.replace("Z", "+00:00")),
            run_format_version=2,
            store_schema_version=manifest.variable_store_schema_version,
        )
    )
    ChildInvocationLedgerV2(root_directory, context).initialize_new_database()

    manifest_json = canonical_json(manifest.to_dict())
    anchor_json = canonical_json(asdict(anchor))
    bootstrap_path = root_directory / "test-bootstrap.json"
    bootstrap_path.write_text(
        canonical_json({"manifest_json": manifest_json, "anchor_json": anchor_json}),
        encoding="utf-8",
    )
    return run_id, root_workflow_id, str(root_directory), str(bootstrap_path), revisions


def _d5_loop_call_fixture(
    root_id: str,
    child_id: str,
    grandchild_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    root_loop = "/do/2/repeat-loop"
    child_iteration_scope = "/do/2/child-loop/do"
    root_tasks = [
        {
            "initialize-count": {
                "call": "codexbridge-variable",
                "with": {
                    "operation": "initialize",
                    "declaration_id": "count",
                    "scope": "workflow",
                    "value": 0,
                },
            }
        },
        {
            "initialize-items": {
                "call": "codexbridge-variable",
                "with": {
                    "operation": "initialize",
                    "declaration_id": "items",
                    "scope": "workflow",
                    "value": [],
                },
            }
        },
        {
            "repeat-loop": {
                "metadata": {
                    "codexbridge-loop": {
                        "version": 1,
                        "mode": "while",
                        "condition": ('${ $cbvars.scopes["/do/2/repeat-loop"]["loop-count"] < 2 }'),
                        "max_iterations": 2,
                    }
                },
                "do": [
                    {
                        "increment-loop-count": {
                            "call": "codexbridge-variable",
                            "with": {
                                "operation": "increment",
                                "declaration_id": "loop-count",
                                "scope": root_loop,
                                "by": 1,
                            },
                        }
                    },
                    {
                        "invoke-child": {
                            "call": "codexbridge-workflow",
                            "with": {
                                "definition_id": child_id,
                                "revision": 1,
                                "input": {
                                    "item": (
                                        '${ if $cbvars.scopes["/do/2/repeat-loop"]'
                                        '["loop-count"] == ($index + 1) '
                                        'then .items[$index] else "bad" end }'
                                    )
                                },
                            },
                        }
                    },
                    {
                        "increment-count": {
                            "call": "codexbridge-variable",
                            "with": {
                                "operation": "increment",
                                "declaration_id": "count",
                                "scope": "workflow",
                                "by": 1,
                            },
                        }
                    },
                    {
                        "append-item": {
                            "call": "codexbridge-variable",
                            "with": {
                                "operation": "append",
                                "declaration_id": "items",
                                "scope": "workflow",
                                "value": "${ .item }",
                            },
                        }
                    },
                    {
                        "route-result": {
                            "switch": [
                                {
                                    "break-on-ok": {
                                        "when": "${ .accepted }",
                                        "then": "break-now",
                                    }
                                },
                                {"record-ng": {"then": "continue-while"}},
                            ]
                        }
                    },
                    {
                        "break-now": {
                            "call": "codexbridge-loop-control",
                            "with": {"operation": "break"},
                        }
                    },
                    {"continue-while": {"set": {"seen": True}}},
                ],
            }
        },
        {
            "summarize": {
                "set": {
                    "accepted": (
                        "${ $cbvars.workflow.count == 2 and "
                        '$cbvars.workflow.items == ["NG", "OK"] }'
                    ),
                    "seen": "${ $cbvars.workflow.count }",
                }
            }
        },
    ]
    child_tasks = [
        {
            "initialize-count": {
                "call": "codexbridge-variable",
                "with": {
                    "operation": "initialize",
                    "declaration_id": "count",
                    "scope": "workflow",
                    "value": 0,
                },
            }
        },
        {
            "initialize-items": {
                "call": "codexbridge-variable",
                "with": {
                    "operation": "initialize",
                    "declaration_id": "items",
                    "scope": "workflow",
                    "value": [],
                },
            }
        },
        {
            "child-loop": {
                "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                "for": {"in": "${ [0, 1] }", "each": "inner", "at": "inner_index"},
                "do": [
                    {
                        "increment-scoped": {
                            "call": "codexbridge-variable",
                            "with": {
                                "operation": "increment",
                                "declaration_id": "child-loop-count",
                                "scope": child_iteration_scope,
                                "by": 1,
                            },
                        }
                    },
                    {
                        "route-inner": {
                            "switch": [
                                {
                                    "continue-first": {
                                        "when": "${ $inner_index == 0 }",
                                        "then": "continue-now",
                                    }
                                },
                                {"append-second": {"then": "append-item"}},
                            ]
                        }
                    },
                    {
                        "continue-now": {
                            "call": "codexbridge-loop-control",
                            "with": {"operation": "continue"},
                        }
                    },
                    {
                        "append-item": {
                            "call": "codexbridge-variable",
                            "with": {
                                "operation": "append",
                                "declaration_id": "items",
                                "scope": "workflow",
                                "value": "${ .item }",
                            },
                        }
                    },
                ],
            }
        },
        {
            "invoke-grandchild": {
                "call": "codexbridge-workflow",
                "with": {
                    "definition_id": grandchild_id,
                    "revision": 1,
                    "input": {"item": "${ .[-1].item }"},
                },
            }
        },
        {
            "return-grandchild": {
                "set": {
                    "accepted": "${ .accepted }",
                    "item": "${ .item }",
                    "optional": "${ .optional }",
                    "count": "${ $cbvars.workflow.count }",
                    "value": "${ $cbvars.workflow.count }",
                    "local_items": "${ $cbvars.workflow.items }",
                    "grandchild_count": "${ .count }",
                    "grandchild_items": "${ .local_items }",
                }
            }
        },
    ]
    grandchild_tasks = [
        {
            "result": {
                "set": {
                    "accepted": '${ .item == "OK" }',
                    "item": "${ .item }",
                    "optional": "${ .optional }",
                    "count": 1,
                    "local_items": ["${ .item }"],
                }
            }
        }
    ]
    for tasks in (root_tasks, child_tasks, grandchild_tasks):
        _preserve_variable_task_inputs(tasks)
    return (
        _definition(ROOT_NAME, root_tasks),
        _definition(CHILD_NAME, child_tasks),
        _definition(GRANDCHILD_NAME, grandchild_tasks),
    )


def _d5_loop_call_contracts() -> dict[str, dict[str, Any]]:
    root_contract = _contract(kind="root", with_variables=True)
    root_contract["variables"].append(
        {
            "declaration_id": "loop-count",
            "name": "loop-count",
            "owner_scope": "/do/2/repeat-loop",
            "value_schema": {"type": "integer"},
            "sensitivity": "public",
            "initial": 0,
        }
    )
    child_contract = _contract(kind="child", with_variables=True)
    child_contract["variables"].append(
        {
            "declaration_id": "child-loop-count",
            "name": "child-loop-count",
            "owner_scope": "/do/2/child-loop/do",
            "value_schema": {"type": "integer"},
            "sensitivity": "public",
            "initial": 0,
        }
    )
    return {
        "root": root_contract,
        "child": child_contract,
        "grandchild": _contract(kind="grandchild", with_variables=True),
    }


def _run_worker(
    root_directory: str,
    bootstrap_path: str,
    mode: str,
    *,
    prepared_path: str | None = None,
    wrong_workflow_id: str | None = None,
) -> subprocess.CompletedProcess[str]:
    repository_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    paths = [str(repository_root / "src")]
    inherited_path = environment.get("PYTHONPATH")
    if inherited_path:
        paths.append(inherited_path)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    arguments = [
        sys.executable,
        str(Path(__file__).with_name("d6_i3a_native_child_worker.py")),
        mode,
        root_directory,
        bootstrap_path,
    ]
    if prepared_path is not None:
        arguments.append(prepared_path)
    if wrong_workflow_id is not None:
        arguments.append(wrong_workflow_id)
    return subprocess.run(
        arguments,
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _read_dbos_rows(database: Path) -> list[tuple[str, str, str | None]]:
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT workflow_uuid, status, parent_workflow_id "
            "FROM workflow_status ORDER BY workflow_uuid"
        ).fetchall()


def _read_operation_child_ids(database: Path) -> list[str]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT child_workflow_id FROM operation_outputs "
            "WHERE child_workflow_id IS NOT NULL ORDER BY function_id"
        ).fetchall()
    return [row[0] for row in rows]


def _read_child_bindings(database: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT binding_json FROM child_invocations ORDER BY created_at, invocation_sha256"
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _read_receipts(database: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT invocation_sha256, binding_sha256, result_json "
            "FROM child_receipts ORDER BY invocation_sha256"
        ).fetchall()


def _read_variable_state(database: Path, run_id: str) -> dict[str, Any]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT declaration_id, value_json FROM variable_states "
            "WHERE run_id=? AND frame_id='workflow-root' ORDER BY declaration_id",
            (run_id,),
        ).fetchall()
        count = connection.execute(
            "SELECT count(*) FROM variable_mutations WHERE run_id=?", (run_id,)
        ).fetchone()[0]
    return {"values": {name: json.loads(value) for name, value in rows}, "mutation_count": count}


def _read_scoped_variable_states(database: Path, run_id: str) -> list[tuple[str, str, Any]]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT frame_id, declaration_id, value_json FROM variable_states "
            "WHERE run_id=? AND frame_id!='workflow-root' ORDER BY frame_id, declaration_id",
            (run_id,),
        ).fetchall()
    return [(frame_id, name, json.loads(value)) for frame_id, name, value in rows]


def _reopen_snapshot_and_ledger(
    root: Path, bootstrap_path: Path
) -> tuple[D6PinnedRevisionSnapshot, ChildInvocationLedgerV2]:
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
        root,
        bootstrap["manifest_json"],
        bootstrap["anchor_json"],
    )
    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    return snapshot, ledger


def _prepare_root_child(
    root_text: str,
    bootstrap_text: str,
) -> tuple[Any, Any]:
    root = Path(root_text)
    bootstrap = json.loads(Path(bootstrap_text).read_text(encoding="utf-8"))
    snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
        root,
        bootstrap["manifest_json"],
        bootstrap["anchor_json"],
    )
    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    ledger.verify_root_binding_readonly()
    edge = next(
        item
        for item in snapshot.context.graph_plan.edges
        if item.caller == snapshot.context.graph_plan.root
    )
    prepared = D6ChildWorkflowPreparer(snapshot, ledger).prepare_child(
        None,
        edge.node_pointer,
        (0,),
        parent_eval_data={"items": ["alpha", "beta"]},
        jq_variables={"item": "alpha", "index": 0},
    )
    return snapshot, prepared


def test_native_child_execution_replays_receipts_after_root_crash(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    marker = root / "crash-result.json"

    first = _run_worker(root_text, bootstrap_text, "start-crash", prepared_path=str(marker))
    assert first.returncode == 86, first.stdout + first.stderr
    expected = {
        "accepted": True,
        "seen": 4,
    }
    assert json.loads(marker.read_text(encoding="utf-8")) == expected

    database = root / "dbos.sqlite"
    before = _read_dbos_rows(database)
    assert len(before) == 9
    before_by_id = {row[0]: row for row in before}
    assert before_by_id[root_workflow_id][1:] == ("PENDING", None)
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 8
    assert len({row["child_workflow_id"] for row in bindings}) == 8
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 8
    root_state_before = _read_variable_state(root / "variables.sqlite", _run_id)
    assert root_state_before == {
        "values": {"count": 4, "items": ["alpha", "alpha", "beta", "beta"]},
        "mutation_count": 11,
    }
    root_invocations = [row for row in bindings if row["parent_execution_id"] == _run_id]
    assert len({row["node_pointer"] for row in root_invocations}) == 2
    assert {tuple(row["iteration_vector"]) for row in root_invocations} == {(0,), (1,)}
    child_variable_states: dict[str, dict[str, Any]] = {}
    for binding in bindings:
        child_row = before_by_id[binding["child_workflow_id"]]
        assert child_row[1] == "SUCCESS"
        assert child_row[2] == binding["parent_workflow_id"]
        child_directory = root / "children" / binding["child_execution_id"]
        assert (child_directory / "variables.sqlite").is_file()
        child_state = _read_variable_state(
            child_directory / "variables.sqlite",
            binding["child_execution_id"],
        )
        child_input = json.loads((child_directory / "input.json").read_text(encoding="utf-8"))
        assert child_state["values"] == {"count": 1, "items": [child_input["item"]]}
        assert child_state["mutation_count"] == 5
        child_variable_states[binding["child_execution_id"]] = child_state
    child_operations = _read_operation_child_ids(database)
    assert len(child_operations) == 16
    assert set(child_operations) == {row["child_workflow_id"] for row in bindings}

    receipts_before = _read_receipts(root / "child-invocations.sqlite")
    recovered = _run_worker(root_text, bootstrap_text, "recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == expected
    after = _read_dbos_rows(database)
    assert len(after) == 9
    assert all(row[1] == "SUCCESS" for row in after)
    assert _read_operation_child_ids(database) == child_operations
    assert _read_receipts(root / "child-invocations.sqlite") == receipts_before
    assert _read_variable_state(root / "variables.sqlite", _run_id) == root_state_before
    assert {
        child_id: _read_variable_state(root / "children" / child_id / "variables.sqlite", child_id)
        for child_id in child_variable_states
    } == child_variable_states


def test_invalid_child_input_fails_before_native_child_dispatch(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", root_items=[7]
    )
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode != 0
    rows = _read_dbos_rows(Path(root_text) / "dbos.sqlite")
    assert rows == [(root_workflow_id, "ERROR", None)]
    assert _read_operation_child_ids(Path(root_text) / "dbos.sqlite") == []
    assert _read_child_bindings(Path(root_text) / "child-invocations.sqlite") == []
    assert _read_receipts(Path(root_text) / "child-invocations.sqlite") == []


def test_invalid_child_output_has_no_success_receipt_or_root_result(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", root_items=["alpha"], invalid_grandchild_output=True
    )
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode != 0
    rows = _read_dbos_rows(Path(root_text) / "dbos.sqlite")
    assert len(rows) == 3
    rows_by_id = {row[0]: row for row in rows}
    assert rows_by_id[root_workflow_id][1] == "ERROR"
    assert sum(row[1] == "ERROR" for row in rows) == 3
    assert _read_receipts(Path(root_text) / "child-invocations.sqlite") == []


def test_tampered_pinned_graph_fails_before_child_dispatch(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run"
    )
    graph = Path(root_text) / "d6-pinned-snapshot-v1" / "child-workflow-graph.json"
    graph.write_bytes(b"{}")
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode != 0
    rows = _read_dbos_rows(Path(root_text) / "dbos.sqlite")
    assert rows == [(root_workflow_id, "ERROR", None)]
    assert _read_operation_child_ids(Path(root_text) / "dbos.sqlite") == []


def test_dbos_root_workflow_id_must_match_pinned_manifest(tmp_path: Path) -> None:
    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run"
    )
    wrong_id = str(uuid4())
    result = _run_worker(
        root_text,
        bootstrap_text,
        "start-wrong-root-id",
        wrong_workflow_id=wrong_id,
    )
    assert result.returncode != 0
    rows = _read_dbos_rows(Path(root_text) / "dbos.sqlite")
    assert rows == [(wrong_id, "ERROR", None)]
    assert _read_operation_child_ids(Path(root_text) / "dbos.sqlite") == []


def test_native_child_rejects_a_missing_dbos_parent(tmp_path: Path) -> None:
    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run"
    )
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    prepared_path = Path(root_text) / "prepared-child.json"
    prepared_path.write_text(prepared.durable_input.to_json(), encoding="utf-8")

    result = _run_worker(
        root_text,
        bootstrap_text,
        "start-child-top-level",
        prepared_path=str(prepared_path),
    )
    assert result.returncode != 0
    rows = _read_dbos_rows(Path(root_text) / "dbos.sqlite")
    assert rows == [(prepared.binding.child_workflow_id, "ERROR", None)]
    assert _read_receipts(Path(root_text) / "child-invocations.sqlite") == []
    assert snapshot.context.manifest.workflow_id not in {row[0] for row in rows}


def test_child_result_envelope_rejects_binding_and_result_tampering(tmp_path: Path) -> None:
    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run"
    )
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    binding = prepared.binding
    contract = snapshot.revision(
        binding.child_definition_id,
        binding.child_definition_revision,
    ).contract
    result = {"accepted": True, "item": "alpha", "optional": "default"}
    result_json = canonical_json(result)
    envelope = {
        "version": 1,
        "workflow_id": binding.child_workflow_id,
        "parent_workflow_id": binding.parent_workflow_id,
        "invocation_sha256": binding.invocation_sha256,
        "binding_sha256": binding.binding_sha256,
        "result_json": result_json,
        "result_sha256": sha256_json(result),
    }
    verified, verified_json = _verify_child_result(
        canonical_json(envelope),
        binding=binding,
        parent_workflow_id=binding.parent_workflow_id,
        child_workflow_id=binding.child_workflow_id,
        contract=contract,
    )
    assert verified == result
    assert verified_json == result_json

    for field in ("binding_sha256", "result_sha256"):
        tampered = dict(envelope)
        tampered[field] = "0" * 64
        with pytest.raises(D6NativeExecutionError):
            _verify_child_result(
                canonical_json(tampered),
                binding=binding,
                parent_workflow_id=binding.parent_workflow_id,
                child_workflow_id=binding.child_workflow_id,
                contract=contract,
            )


def test_d5_loop_child_graph_recovers_after_child_receipt_before_parent_loop_finishes(
    tmp_path: Path,
) -> None:
    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d5-run",
        with_variables=True,
        definition_factory=_d5_loop_call_fixture,
        contract_overrides=_d5_loop_call_contracts(),
        root_input_override={"items": ["NG", "OK"]},
    )
    root = Path(root_text)
    marker = root / "crash-after-second-receipt.txt"

    interrupted = _run_worker(
        root_text,
        bootstrap_text,
        "start-crash-after-receipt",
        prepared_path=str(marker),
    )

    interrupted_output = interrupted.stdout + interrupted.stderr
    assert interrupted.returncode == 86, interrupted_output[-3000:]
    assert marker.read_text(encoding="ascii") == "child-receipt-committed"
    interrupted_rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(interrupted_rows) == 3
    assert {
        status
        for workflow_id, status, _parent in interrupted_rows
        if workflow_id != root_workflow_id
    } == {"SUCCESS"}
    assert (
        next(
            status
            for workflow_id, status, _parent in interrupted_rows
            if workflow_id == root_workflow_id
        )
        == "PENDING"
    )
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 2
    before_root_variables = _read_variable_state(root / "variables.sqlite", run_id)
    before_root_scoped_variables = _read_scoped_variable_states(root / "variables.sqlite", run_id)
    first_root_child = next(
        binding
        for binding in _read_child_bindings(root / "child-invocations.sqlite")
        if binding["parent_execution_id"] == run_id
    )
    first_child_variables = _read_variable_state(
        root / "children" / first_root_child["child_execution_id"] / "variables.sqlite",
        first_root_child["child_execution_id"],
    )
    first_child_scoped_variables = _read_scoped_variable_states(
        root / "children" / first_root_child["child_execution_id"] / "variables.sqlite",
        first_root_child["child_execution_id"],
    )

    recovered = _run_worker(root_text, bootstrap_text, "recover")

    assert recovered.returncode == 0, recovered.stdout[-3000:]
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.removeprefix("D6_I3A_RESULT=")) == {
        "accepted": True,
        "seen": 2,
    }
    rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(rows) == 5
    assert all(status == "SUCCESS" for _workflow_id, status, _parent in rows)
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    root_calls = [item for item in bindings if item["parent_execution_id"] == run_id]
    grandchild_calls = [item for item in bindings if item not in root_calls]
    assert len(root_calls) == 2
    assert {tuple(item["iteration_vector"]) for item in root_calls} == {(0,), (1,)}
    assert len({item["invocation_sha256"] for item in root_calls}) == 2
    assert len(grandchild_calls) == 2
    assert {tuple(item["iteration_vector"]) for item in grandchild_calls} == {()}
    assert {item["parent_execution_id"] for item in grandchild_calls} == {
        item["child_execution_id"] for item in root_calls
    }
    assert len(_read_receipts(root / "child-invocations.sqlite")) == 4
    assert len(set(_read_operation_child_ids(root / "dbos.sqlite"))) == 4

    after_root_variables = _read_variable_state(root / "variables.sqlite", run_id)
    # The second receipt is the first root-to-child result. The root is still
    # replaying that call when the process exits, so its post-call mutations
    # have not been applied yet.
    assert before_root_variables["values"] == {"count": 0, "items": []}
    assert after_root_variables["values"]["count"] == 2
    assert after_root_variables["values"]["items"] == ["NG", "OK"]
    assert [(name, value) for _, name, value in before_root_scoped_variables] == [("loop-count", 1)]
    after_root_scoped_variables = _read_scoped_variable_states(root / "variables.sqlite", run_id)
    assert [(name, value) for _, name, value in after_root_scoped_variables] == [("loop-count", 2)]
    for binding in root_calls:
        child_database = root / "children" / binding["child_execution_id"] / "variables.sqlite"
        child_state = _read_variable_state(
            child_database,
            binding["child_execution_id"],
        )
        item = "NG" if binding["iteration_vector"] == [0] else "OK"
        assert child_state["values"] == {"count": 0, "items": [item]}
        assert child_state["mutation_count"] == 7
        scoped_state = _read_scoped_variable_states(child_database, binding["child_execution_id"])
        assert len(scoped_state) == 2
        assert all(name == "child-loop-count" and value == 1 for _, name, value in scoped_state)
    first_child_after = _read_variable_state(
        root / "children" / first_root_child["child_execution_id"] / "variables.sqlite",
        first_root_child["child_execution_id"],
    )
    assert first_child_after == first_child_variables
    assert (
        _read_scoped_variable_states(
            root / "children" / first_root_child["child_execution_id"] / "variables.sqlite",
            first_root_child["child_execution_id"],
        )
        == first_child_scoped_variables
    )
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
    )
    assert projection.status == "succeeded"
    assert projection.result == {"accepted": True, "seen": 2}
