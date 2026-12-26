from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import anyio
import httpx2 as httpx
import pytest
import yaml
from mcp import ClientSession

from codex_bridge.workflows.child_workflow_graph import validate_d6_definition
from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    canonical_json,
    compile_contract,
    sha256_json,
)
from codex_bridge.workflows.d6_agent_runtime import (
    D6AgentRuntimeError,
    d6_child_agent_request_digest_v1,
    list_d6_owned_agent_handles_v1,
    verify_d6_agent_authority_v1,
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
    _pure_action_step_body,
    _verify_child_result,
    d6_native_execution_reason,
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
    child_transform_export: bool = False,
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

    if child_transform_export:

        def add_child_transform(tasks: list[dict[str, Any]]) -> None:
            for task in tasks:
                spec = next(iter(task.values()))
                if spec.get("call") == "codexbridge-workflow":
                    spec["output"] = {
                        "as": (
                            '${ {"accepted": .accepted, "item": .item, '
                            '"optional": .optional, "checkpoint_mark": "transformed"} }'
                        )
                    }
                    spec["export"] = {"as": '${ {"last_child_mark": .checkpoint_mark} }'}
                nested = spec.get("do")
                if type(nested) is list:
                    add_child_transform(nested)

        for definition_tasks in (root_tasks, child_tasks, grandchild_tasks):
            add_child_transform(definition_tasks)
        root_tasks[-1]["summarize"]["then"] = "exit"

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
    graph_revision_keys = {(node.definition_id, node.revision) for node in graph_plan.nodes}
    pinned_revisions = {
        key: revision for key, revision in revisions.items() if key in graph_revision_keys
    }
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
            for revision in (root_revision, *pinned_revisions.values())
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
    agent_state_path: str | None = None,
    timeout_seconds: float = 120,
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
    if agent_state_path is not None:
        arguments.append(agent_state_path)
    return subprocess.run(
        arguments,
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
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


def _read_operation_identities(
    database: Path,
) -> list[tuple[str, int, str, str | None, str | None]]:
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT workflow_uuid, function_id, function_name, child_workflow_id, serialization "
            "FROM operation_outputs ORDER BY workflow_uuid, function_id"
        ).fetchall()


def _read_d6_node_observation_rows(
    run_directory: Path,
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    database = run_directory / "d6-node-observations.sqlite"
    if not database.is_file():
        return [], []
    with sqlite3.connect(database) as connection:
        attempts = connection.execute(
            "SELECT attempt_id, execution_id, workflow_id, definition_id, "
            "definition_revision, binding_digest, invocation_sha256, created_at "
            "FROM attempts ORDER BY rowid"
        ).fetchall()
        events = connection.execute(
            "SELECT event_id, attempt_id, sequence, kind, node_pointer, "
            "iteration_vector_json, task_ordinal, operation, failure_phase, observed_at, "
            "branch_class, case_index, target_node_pointer, loop_mode, control_kind, "
            "target_loop_pointer, termination, propagated "
            "FROM events ORDER BY event_id"
        ).fetchall()
    return attempts, events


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
    operation_identities_before = _read_operation_identities(database)
    assert len(before) == 9
    before_by_id = {row[0]: row for row in before}
    assert before_by_id[root_workflow_id][1:] == ("PENDING", None)
    attempts_before, events_before = _read_d6_node_observation_rows(root)
    root_attempts_before = [row for row in attempts_before if row[1] == _run_id]
    assert len(root_attempts_before) == 1
    first_root_attempt_id = root_attempts_before[0][0]
    first_root_events = [row for row in events_before if row[1] == first_root_attempt_id]
    assert first_root_events[0][3] == "attempt_started"
    assert first_root_events[-1][3] == "attempt_returned"
    assert all(row[2] == index for index, row in enumerate(first_root_events, start=1))
    assert root_attempts_before[0][1:3] == (_run_id, root_workflow_id)
    assert len(attempts_before) == len(before)
    assert {row[2] for row in attempts_before} == {
        workflow_id for workflow_id, _status, _parent in before
    }
    child_attempts_before = [row for row in attempts_before if row[1] != _run_id]
    assert len({row[1] for row in child_attempts_before}) == len(child_attempts_before)
    assert len({row[2] for row in child_attempts_before}) == len(child_attempts_before)
    assert all(row[4] == 1 and row[6] is not None for row in child_attempts_before)
    root_task_starts = [row for row in first_root_events if row[3] == "task_started"]
    pointer_vectors: dict[str, set[str | None]] = {}
    for row in root_task_starts:
        pointer_vectors.setdefault(row[4], set()).add(row[5])
    assert any(len(vectors) > 1 for vectors in pointer_vectors.values())
    started_occurrences = {(row[4], row[5], row[6], row[7]) for row in root_task_starts}
    completed_occurrences = {
        (row[4], row[5], row[6], row[7]) for row in first_root_events if row[3] == "task_completed"
    }
    assert started_occurrences == completed_occurrences
    assert b"alpha" not in (root / "d6-node-observations.sqlite").read_bytes()
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 8
    assert len({row["child_workflow_id"] for row in bindings}) == 8
    assert {row[6] for row in child_attempts_before} == {
        row["invocation_sha256"] for row in bindings
    }
    child_attempt_by_id = {row[0]: row for row in child_attempts_before}
    child_pointer_instances: dict[tuple[str, str, str | None], set[str]] = {}
    for event in events_before:
        attempt = child_attempt_by_id.get(event[1])
        if attempt is not None and event[3] == "task_started":
            key = (attempt[3], event[4], event[5])
            child_pointer_instances.setdefault(key, set()).add(attempt[1])
    assert any(len(execution_ids) > 1 for execution_ids in child_pointer_instances.values())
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
    attempts_after, events_after = _read_d6_node_observation_rows(root)
    root_attempts_after = [row for row in attempts_after if row[1] == _run_id]
    assert len(root_attempts_after) == 2
    assert root_attempts_after[0] == root_attempts_before[0]
    assert root_attempts_after[0][0] != root_attempts_after[1][0]
    assert attempts_after[: len(attempts_before)] == attempts_before
    assert events_after[: len(events_before)] == events_before
    second_root_events = [row for row in events_after if row[1] == root_attempts_after[1][0]]
    assert second_root_events[0][3] == "attempt_started"
    assert second_root_events[-1][3] == "attempt_returned"
    assert _read_operation_identities(database) == operation_identities_before
    assert _read_operation_child_ids(database) == child_operations
    assert _read_receipts(root / "child-invocations.sqlite") == receipts_before
    assert _read_variable_state(root / "variables.sqlite", _run_id) == root_state_before
    assert {
        child_id: _read_variable_state(root / "children" / child_id / "variables.sqlite", child_id)
        for child_id in child_variable_states
    } == child_variable_states


def test_d6_ped_records_root_child_and_verified_parent_receipts(tmp_path: Path) -> None:
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot
    from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
    from codex_bridge.workflows.strict_executor import (
        _d6_execution_checkpoint_binding,
        _initialize_d6_execution_checkpoint_store,
    )

    run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d6-ped",
        with_variables=False,
        root_input_override={"items": ["alpha"]},
        child_transform_export=True,
    )
    root = Path(root_text)
    bootstrap = json.loads(Path(bootstrap_text).read_text(encoding="utf-8"))
    snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
        root,
        bootstrap["manifest_json"],
        bootstrap["anchor_json"],
    )
    manifest = snapshot.context.manifest
    assert _initialize_d6_execution_checkpoint_store(root, manifest)

    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode == 0, result.stdout + result.stderr
    result_line = next(
        line for line in result.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == {"accepted": True, "seen": 1}

    root_store = ExecutionCheckpointStore.open_existing(
        root,
        _d6_execution_checkpoint_binding(manifest),
    )
    root_binding = root_store.read_binding()
    assert root_binding.run_id == run_id
    assert root_binding.workflow_id == manifest.workflow_id
    assert root_binding.execution_id == run_id
    assert root_binding.definition_id == manifest.definition_id
    assert root_binding.definition_revision == manifest.definition_revision
    assert root_binding.normalized_input_sha256 == manifest.normalized_input_sha256
    root_records = root_store.list_checkpoints(limit=1000)
    loop_pre = next(
        record
        for record in root_records
        if record.kind == "PRE" and record.invocation.node_pointer == "/do/0/items_loop"
    )
    root_posts = [record for record in root_records if record.kind == "POST"]
    loop_post = next(
        record for record in root_posts if record.invocation.node_pointer == "/do/0/items_loop"
    )
    assert root_records.index(loop_pre) < root_records.index(loop_post)
    assert loop_pre.invocation.iteration_vector == loop_post.invocation.iteration_vector == ()
    assert loop_pre.invocation.scope == loop_post.invocation.scope
    assert loop_pre.invocation.ordinal == loop_post.invocation.ordinal
    assert loop_pre.invocation.ordinal > 0
    assert loop_pre.effective_input is not None
    assert loop_pre.effective_input.value == {"items": ["alpha"]}
    assert loop_post.effective_output is not None
    assert loop_post.control.state["loop_owner"]["iteration_result_count"] == 1
    exit_post = next(
        record for record in root_posts if record.invocation.node_pointer == "/do/1/summarize"
    )
    assert exit_post.control.state["branch"] == "exit"
    assert exit_post.next_position.value["scope_terminal"] is True

    root_child_posts = [
        record for record in root_posts if record.invocation.node_pointer.endswith("/invoke_child")
    ]
    assert len(root_child_posts) == 1
    parent_post = root_child_posts[0]
    assert parent_post.effective_output is not None
    assert parent_post.effective_output.value["checkpoint_mark"] == "transformed"
    assert parent_post.variables.value["context"]["last_child_mark"] == "transformed"
    assert {item.evidence_type for item in parent_post.evidence_refs} == {
        "d6-child-ledger-receipt",
        "d6-child-dbos-workflow",
    }
    assert all(item.digest_sha256 for item in parent_post.evidence_refs)

    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 4
    child_call_records: list[tuple[str, tuple[int, ...]]] = []
    child_execution_ids: set[str] = set()
    for raw_binding in bindings:
        binding = ledger.read_child_record(raw_binding["invocation_sha256"]).binding
        child_directory = root / "children" / binding.child_execution_id
        assert (child_directory / "execution_checkpoints.sqlite").is_file()
        child_store = ExecutionCheckpointStore.open_existing(
            child_directory,
            _d6_execution_checkpoint_binding(manifest, binding),
        )
        child_binding = child_store.read_binding()
        assert child_binding.execution_id == binding.child_execution_id
        assert child_binding.workflow_id == binding.child_workflow_id
        assert child_binding.definition_id == binding.child_definition_id
        assert child_binding.definition_revision == binding.child_definition_revision
        assert child_binding.normalized_input_sha256 == binding.normalized_input_sha256
        records = child_store.list_checkpoints(limit=1000)
        assert records
        assert any(record.kind == "PRE" for record in records)
        assert any(record.kind == "POST" for record in records)
        assert all(
            record.invocation.execution_id == binding.child_execution_id for record in records
        )
        posts = [record for record in records if record.kind == "POST"]
        grandchild_post = next(
            (
                record
                for record in posts
                if record.invocation.node_pointer == "/do/0/invoke_grandchild"
            ),
            None,
        )
        if grandchild_post is not None:
            grandchild_pre = next(
                record
                for record in records
                if record.kind == "PRE"
                and record.invocation.node_pointer == "/do/0/invoke_grandchild"
            )
            assert records.index(grandchild_pre) < records.index(grandchild_post)
            assert grandchild_pre.invocation.iteration_vector == ()
            assert grandchild_pre.invocation.scope == grandchild_post.invocation.scope
            assert grandchild_pre.invocation.ordinal == grandchild_post.invocation.ordinal
            assert grandchild_pre.invocation.ordinal > 0
            assert grandchild_pre.effective_input is not None
            assert grandchild_pre.effective_input.value == {
                "item": "alpha",
                "optional": "default",
            }
            assert grandchild_post.effective_output is not None
            assert grandchild_post.effective_output.value["checkpoint_mark"] == "transformed"
            assert grandchild_post.variables.value["context"]["last_child_mark"] == "transformed"
            assert {item.evidence_type for item in grandchild_post.evidence_refs} == {
                "d6-child-ledger-receipt",
                "d6-child-dbos-workflow",
            }
            child_call_records.append(
                (
                    grandchild_post.invocation.node_pointer,
                    grandchild_post.invocation.iteration_vector,
                )
            )
            child_execution_ids.add(grandchild_post.invocation.execution_id)
        else:
            grandchild_result_pre = next(
                record
                for record in records
                if record.kind == "PRE" and record.invocation.node_pointer == "/do/0/result"
            )
            grandchild_result_post = next(
                record
                for record in records
                if record.kind == "POST" and record.invocation.node_pointer == "/do/0/result"
            )
            assert records.index(grandchild_result_pre) < records.index(grandchild_result_post)
            assert grandchild_result_pre.effective_input is not None
            assert grandchild_result_pre.effective_input.value == {
                "item": "alpha",
                "optional": "default",
            }
            assert grandchild_result_post.effective_output is not None
            assert grandchild_result_post.effective_output.value == {
                "accepted": True,
                "item": "alpha",
                "optional": "default",
            }
    assert len(child_call_records) == 2
    assert len(set(child_call_records)) == 1
    assert len(child_execution_ids) == 2


@pytest.mark.parametrize("receipt_state", ["verified", "missing", "mismatched"])
def test_d6_child_evidence_uses_persisted_receipt_and_native_result_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt_state: str,
) -> None:
    from codex_bridge.workflows import d6_native_executor
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2

    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / receipt_state,
        with_variables=False,
    )
    root = Path(root_text)
    bootstrap = json.loads(Path(bootstrap_text).read_text(encoding="utf-8"))
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    manifest = snapshot.context.manifest
    binding = prepared.binding
    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    output = {"accepted": True, "item": "alpha", "optional": "default"}
    output_json = canonical_json(output)
    prepared.variable_runtime.record_child_output(output)
    persisted_receipt = ledger.read_receipt(binding.invocation_sha256)
    assert persisted_receipt is not None

    original_read_receipt = ledger.read_receipt
    read_count = 0

    def read_receipt_with_evidence_case(invocation_sha256: str) -> Any:
        nonlocal read_count
        read_count += 1
        receipt = original_read_receipt(invocation_sha256)
        if read_count != 2:
            return receipt
        if receipt_state == "missing":
            return None
        if receipt_state == "mismatched":
            assert receipt is not None
            return replace(receipt, result_sha256="f" * 64)
        return receipt

    monkeypatch.setattr(ledger, "read_receipt", read_receipt_with_evidence_case)

    native_result = canonical_json(
        {
            "version": 1,
            "workflow_id": binding.child_workflow_id,
            "parent_workflow_id": root_workflow_id,
            "invocation_sha256": binding.invocation_sha256,
            "binding_sha256": binding.binding_sha256,
            "result_json": output_json,
            "result_sha256": sha256_json(output),
        }
    )
    handle = SimpleNamespace(
        workflow_id=binding.child_workflow_id,
        get_result=lambda: native_result,
    )
    monkeypatch.setattr(
        d6_native_executor,
        "DBOS",
        SimpleNamespace(
            workflow_id=root_workflow_id,
            start_workflow=lambda *_args: handle,
        ),
    )
    monkeypatch.setattr(
        d6_native_executor,
        "SetWorkflowID",
        lambda _workflow_id: nullcontext(),
    )
    monkeypatch.setattr(
        d6_native_executor,
        "_dbos_parent_and_status",
        lambda *_args: (root_workflow_id, "SUCCESS"),
    )

    prepared_input_json = prepared.durable_input.to_json()

    def prepare_step(_step_name: str) -> Any:
        def run_prepare(
            _root_directory: str,
            _manifest_json: str,
            _anchor_json: str,
            _parent_binding_json: str,
            node_pointer: str,
            iteration_vector: list[int],
            parent_eval_data: Any,
            jq_variables: dict[str, Any],
            parent_execution_id: str,
            parent_workflow_id: str,
        ) -> str:
            return canonical_json(
                {
                    "version": 1,
                    "parent_execution_id": parent_execution_id,
                    "parent_workflow_id": parent_workflow_id,
                    "node_pointer": node_pointer,
                    "iteration_vector": iteration_vector,
                    "parent_eval_sha256": sha256_json(parent_eval_data),
                    "jq_variables_sha256": sha256_json(jq_variables),
                    "prepared_input_json": prepared_input_json,
                }
            )

        return run_prepare

    def materialize_step(_step_name: str) -> Any:
        return lambda *_args: canonical_json(
            {
                "version": 1,
                "invocation_sha256": binding.invocation_sha256,
                "binding_sha256": binding.binding_sha256,
            }
        )

    def receipt_step(_step_name: str) -> Any:
        return lambda *_args: output_json

    monkeypatch.setattr(d6_native_executor, "_prepare_child_step", prepare_step)
    monkeypatch.setattr(d6_native_executor, "_materialize_child_step", materialize_step)
    monkeypatch.setattr(d6_native_executor, "_receipt_step", receipt_step)

    evidence: list[Any] = []
    diagnostics: list[tuple[str | None, tuple[int, ...] | None]] = []
    recorder = SimpleNamespace(
        add_evidence=lambda _node, _vector, reference: evidence.append(reference),
        unavailable=lambda node, vector: diagnostics.append((node, vector)),
    )
    handlers = d6_native_executor._make_runtime_handlers(
        root_directory=root_text,
        manifest_json=bootstrap["manifest_json"],
        anchor_json=bootstrap["anchor_json"],
        snapshot=snapshot,
        ledger=ledger,
        parent=None,
        parent_execution_id=run_id,
        parent_workflow_id=root_workflow_id,
        revision=snapshot.revision(manifest.definition_id, manifest.definition_revision),
        execution_identity={},
        agent_authority_json=None,
        agent_scope=None,
        scope_plan=None,
        allowed_roots=None,
        checkpoint_recorder=recorder,
    )

    result = handlers[0](
        "child-call",
        "invoke_child",
        {},
        {"item": "alpha"},
        {"index": 0, "item": "alpha"},
        binding.node_pointer,
        binding.iteration_vector,
    )

    assert result == output
    assert read_count == 2
    if receipt_state == "verified":
        assert diagnostics == []
        assert {item.evidence_type for item in evidence} == {
            "d6-child-ledger-receipt",
            "d6-child-dbos-workflow",
        }
        receipt_evidence = next(
            item for item in evidence if item.evidence_type == "d6-child-ledger-receipt"
        )
        assert receipt_evidence.identity == {
            "table": "child_receipts",
            "key": {"invocation_sha256": binding.invocation_sha256},
            "invocation_sha256": binding.invocation_sha256,
            "binding_sha256": binding.binding_sha256,
            "child_execution_id": binding.child_execution_id,
            "child_workflow_id": binding.child_workflow_id,
            "result_sha256": persisted_receipt.result_sha256,
        }
        assert receipt_evidence.digest_sha256 == persisted_receipt.result_sha256
        assert receipt_evidence.digest_sha256 == sha256_json(output)
        dbos_evidence = next(
            item for item in evidence if item.evidence_type == "d6-child-dbos-workflow"
        )
        assert dbos_evidence.identity == {
            "invocation_sha256": binding.invocation_sha256,
            "binding_sha256": binding.binding_sha256,
            "workflow_id": binding.child_workflow_id,
            "parent_workflow_id": root_workflow_id,
            "status": "SUCCESS",
            "result_sha256": sha256_json(native_result),
        }
        assert dbos_evidence.digest_sha256 == sha256_json(native_result)
    else:
        assert evidence == []
        assert diagnostics == [(binding.node_pointer, binding.iteration_vector)]


def test_d6_child_ped_initialization_failure_preserves_child_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
    from codex_bridge.workflows.d6_child_preparation import D6ChildWorkflowPreparer
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot
    from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore

    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d6-ped-failure",
        with_variables=False,
    )
    root = Path(root_text)
    bootstrap = json.loads(Path(bootstrap_text).read_text(encoding="utf-8"))
    snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
        root,
        bootstrap["manifest_json"],
        bootstrap["anchor_json"],
    )
    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    original_binding = ExecutionCheckpointStore.initialize_new_database.__func__
    initialization_calls = 0

    def fail_initialize(cls: Any, *_args: Any, **_kwargs: Any) -> Any:
        nonlocal initialization_calls
        initialization_calls += 1
        raise RuntimeError("injected PED initialization failure")

    monkeypatch.setattr(
        ExecutionCheckpointStore,
        "initialize_new_database",
        classmethod(fail_initialize),
    )
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    child_directory = root / "children" / prepared.binding.child_execution_id
    assert not (child_directory / "execution_checkpoints.sqlite").exists()
    assert ledger.read_child_record(prepared.binding.invocation_sha256).binding == prepared.binding
    assert initialization_calls == 1

    for suffix in ("-wal", "-shm", "-journal"):
        (child_directory / f"execution_checkpoints.sqlite{suffix}").write_bytes(b"old-sidecar")
    repeated = D6ChildWorkflowPreparer(snapshot, ledger).prepare_child(
        None,
        prepared.binding.node_pointer,
        prepared.binding.iteration_vector,
        parent_eval_data={"items": ["alpha", "beta"]},
        jq_variables={"item": "alpha", "index": 0},
    )
    assert repeated.binding == prepared.binding
    assert initialization_calls == 1
    assert not (child_directory / "execution_checkpoints.sqlite").exists()

    monkeypatch.setattr(
        ExecutionCheckpointStore,
        "initialize_new_database",
        classmethod(original_binding),
    )


def test_d6_root_ped_initialization_failure_does_not_change_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows.d6_child_snapshot import D6PinnedRevisionSnapshot
    from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
    from codex_bridge.workflows.strict_executor import _initialize_d6_execution_checkpoint_store

    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d6-root-ped-failure",
        with_variables=True,
    )
    root = Path(root_text)
    bootstrap = json.loads(Path(bootstrap_text).read_text(encoding="utf-8"))
    snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
        root,
        bootstrap["manifest_json"],
        bootstrap["anchor_json"],
    )

    def fail_initialize(cls: Any, *_args: Any, **_kwargs: Any) -> Any:
        del cls
        raise RuntimeError("injected PED initialization failure")

    monkeypatch.setattr(
        ExecutionCheckpointStore,
        "initialize_new_database",
        classmethod(fail_initialize),
    )
    assert not _initialize_d6_execution_checkpoint_store(root, snapshot.context.manifest)
    assert not (root / "execution_checkpoints.sqlite").exists()

    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode == 0, result.stdout + result.stderr
    result_line = next(
        line for line in result.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == {"accepted": True, "seen": 4}
    assert not (root / "execution_checkpoints.sqlite").exists()
    rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(rows) == 9
    assert len({row[0] for row in rows}) == 9


@pytest.mark.parametrize("execution_kind", ["root", "child"])
@pytest.mark.parametrize("failure", ["PRE", "POST", "evidence"])
def test_d6_ped_write_and_evidence_failures_do_not_change_interpreter_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    execution_kind: str,
    failure: str,
) -> None:
    from codex_bridge.workflows.d6_child_ledger_v2 import ChildInvocationLedgerV2
    from codex_bridge.workflows.execution_checkpoints import (
        EvidenceReference,
        ExecutionCheckpointStore,
    )
    from codex_bridge.workflows.interpreter import Interpreter
    from codex_bridge.workflows.strict_executor import (
        _d6_execution_checkpoint_binding,
        _ExecutionCheckpointRecorder,
        _initialize_d6_execution_checkpoint_store,
    )

    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / f"d6-ped-{execution_kind}-{failure}",
        with_variables=False,
    )
    root = Path(root_text)
    snapshot, prepared = _prepare_root_child(root_text, bootstrap_text)
    manifest = snapshot.context.manifest
    ledger = ChildInvocationLedgerV2(root, snapshot.context)
    original_child_binding = ledger.read_child_record(prepared.binding.invocation_sha256).binding
    if execution_kind == "root":
        run_directory = root
        child_binding = None
        revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
        assert _initialize_d6_execution_checkpoint_store(run_directory, manifest)
    else:
        run_directory = root / "children" / prepared.binding.child_execution_id
        child_binding = prepared.binding
        revision = snapshot.revision(
            prepared.binding.child_definition_id,
            prepared.binding.child_definition_revision,
        )
    binding = _d6_execution_checkpoint_binding(manifest, child_binding)
    store = ExecutionCheckpointStore.open_existing(run_directory, binding)
    unavailable: list[tuple[str | None, tuple[int, ...] | None]] = []
    recorder = _ExecutionCheckpointRecorder(
        run_directory,
        manifest,
        store,
        execution_id=binding.execution_id,
        definition_id=binding.definition_id,
        definition_revision=binding.definition_revision,
        binding_digest=binding.binding_digest,
        invocation_domain="codexbridge.d6-ped-invocation.v1",
        unavailable_callback=lambda node_pointer, vector: unavailable.append(
            (node_pointer, vector)
        ),
    )
    if failure == "PRE":
        monkeypatch.setattr(
            store,
            "append_pre",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("PRE failure")),
        )
    elif failure == "POST":
        monkeypatch.setattr(
            store,
            "append_post",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("POST failure")),
        )

    dispatched: list[tuple[str, tuple[int, ...]]] = []

    def child_handler(
        _identity: str,
        _task_name: str,
        _task_spec: dict[str, Any],
        _task_input: Any,
        _variables: dict[str, Any],
        node_pointer: str,
        iteration_vector: tuple[int, ...],
    ) -> dict[str, Any]:
        dispatched.append((node_pointer, iteration_vector))
        bad_identity: Any = {"receipt": "verified"}
        if failure == "evidence":
            bad_identity = {"unserializable": object()}
        recorder.add_evidence(
            node_pointer,
            iteration_vector,
            EvidenceReference("d6-child-ledger-receipt", bad_identity, "a" * 64),
        )
        return {"accepted": True, "item": "alpha", "optional": "default"}

    interpreter = Interpreter(
        revision.definition,
        strict_variable_runtime=None,
        _strict_contract_override=revision.contract,
        _d6_child_call_handler=child_handler,
        _allow_d6_calls=True,
        _d6_observation_enabled=True,
        execution_checkpoint_hook=recorder.record,
    )
    input_value = {"items": ["alpha", "beta"]} if execution_kind == "root" else {"item": "alpha"}
    result = interpreter.run(input_value)
    if execution_kind == "root":
        assert result == {"accepted": True, "seen": 2}
        assert len(dispatched) == 4
        node_suffix = "/invoke_child"
    else:
        assert result == {"accepted": True, "item": "alpha", "optional": "default"}
        assert len(dispatched) == 1
        node_suffix = "/invoke_grandchild"
    assert (
        ledger.read_child_record(prepared.binding.invocation_sha256).binding
        == original_child_binding
    )
    records = store.list_checkpoints(limit=1000)
    assert unavailable
    if failure == "PRE":
        assert records == ()
    elif failure == "POST":
        assert records and all(record.kind == "PRE" for record in records)
    else:
        call_posts = [
            record
            for record in records
            if record.kind == "POST" and record.invocation.node_pointer.endswith(node_suffix)
        ]
        assert call_posts == []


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


def test_corrupt_d6_node_journal_does_not_change_workflow_result(
    tmp_path: Path,
) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    journal = root / "d6-node-observations.sqlite"
    corrupt_bytes = b"not a sqlite database"
    journal.write_bytes(corrupt_bytes)

    result = _run_worker(root_text, bootstrap_text, "start")

    assert result.returncode == 0, result.stdout + result.stderr
    result_line = next(
        line for line in result.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == {"accepted": True, "seen": 4}
    rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(rows) == 9
    assert all(row[1] == "SUCCESS" for row in rows)
    assert any(row[0] == root_workflow_id for row in rows)
    assert journal.read_bytes() == corrupt_bytes


def test_native_d6_graph_executes_root_and_child_agent_calls_with_fake_provider(
    tmp_path: Path,
) -> None:
    def agent_task(name: str) -> dict[str, Any]:
        return {
            name: {
                "call": "codexbridge-agent",
                "with": {
                    "operation": "invoke",
                    "provider": "codex",
                    "target": "default",
                    "session": {"mode": "new"},
                    "prompt": "Return a deterministic fake result.",
                    "bindings": {},
                    "options": {},
                    "response": {"format": "text"},
                    "wait": True,
                },
                "output": {"as": "${ $input }"},
            }
        }

    def definitions(
        root_id: str, child_id: str, grandchild_id: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        root = _definition(
            ROOT_NAME,
            [
                agent_task("shared-agent"),
                {
                    "invoke-child": {
                        "call": "codexbridge-workflow",
                        "with": {
                            "definition_id": child_id,
                            "revision": 1,
                            "input": {"item": "${ .items[0] }"},
                        },
                    }
                },
                {"summary": {"set": {"accepted": "${ .accepted }", "seen": 1}}},
            ],
        )
        child = _definition(
            CHILD_NAME,
            [
                agent_task("shared-agent"),
                {
                    "invoke-grandchild": {
                        "call": "codexbridge-workflow",
                        "with": {
                            "definition_id": grandchild_id,
                            "revision": 1,
                            "input": {"item": "${ .item }"},
                        },
                    }
                },
                {
                    "return-grandchild": {
                        "set": {
                            "accepted": "${ .accepted }",
                            "item": "${ .item }",
                            "optional": "${ .optional }",
                        }
                    }
                },
            ],
        )
        grandchild = _definition(
            GRANDCHILD_NAME,
            [
                {
                    "result": {
                        "set": {
                            "accepted": True,
                            "item": "${ .item }",
                            "optional": "${ .optional }",
                        }
                    }
                }
            ],
        )
        return root, child, grandchild

    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "agent-run",
        root_items=["alpha"],
        definition_factory=definitions,
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    manifest_value = json.loads(bootstrap["manifest_json"])
    authority_json = canonical_json(
        {
            "version": 1,
            "root_run_id": manifest_value["run_id"],
            "root_workflow_id": manifest_value["workflow_id"],
            "root_request_digest": manifest_value["request_digest"],
            "graph_sha256": manifest_value["graph_sha256"],
            "workspace_root": manifest_value["workspace_root"],
            "allowed_roots": [manifest_value["workspace_root"]],
            "port": 18000,
        }
    )
    bootstrap["agent_authority_json"] = authority_json
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")
    fake_state_path = str(root / "fake-agent-state.sqlite")

    result = _run_worker(
        root_text,
        bootstrap_text,
        "start-agent",
        agent_state_path=fake_state_path,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    result_line = next(
        line for line in result.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == {"accepted": True, "seen": 1}
    dbos_rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(dbos_rows) == 3
    assert {row[1] for row in dbos_rows} == {"SUCCESS"}
    assert next(row for row in dbos_rows if row[0] == root_workflow_id)[2] is None
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 2
    assert {row["child_workflow_id"] for row in bindings} == {
        row[0] for row in dbos_rows if row[0] != root_workflow_id
    }
    root_agent = sqlite3.connect(root / "agent_invocations.sqlite")
    try:
        root_count = root_agent.execute("SELECT count(*) FROM invocations").fetchone()[0]
        root_state = root_agent.execute("SELECT dispatch_state FROM invocations").fetchone()[0]
    finally:
        root_agent.close()
    assert root_count == 1
    assert root_state == "ACCEPTED"
    direct_child = next(item for item in bindings if item["parent_execution_id"] == run_id)
    child_agent = sqlite3.connect(
        root / "children" / direct_child["child_execution_id"] / "agent_invocations.sqlite"
    )
    try:
        child_count = child_agent.execute("SELECT count(*) FROM invocations").fetchone()[0]
        child_state = child_agent.execute("SELECT dispatch_state FROM invocations").fetchone()[0]
    finally:
        child_agent.close()
    assert child_count == 1
    assert child_state == "ACCEPTED"
    with sqlite3.connect(fake_state_path) as connection:
        assert connection.execute("SELECT count(*) FROM dispatches").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 2
        handles = [
            json.loads(row[0]) for row in connection.execute("SELECT handle_json FROM dispatches")
        ]
    assert len({(item["thread_id"], item["turn_id"]) for item in handles}) == 2

    snapshot, child_ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
    baseline_projection = project_d6_tree_status(
        snapshot,
        child_ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        agent_authority_json=authority_json,
    )
    agent_counts_before = []
    for agent_database in (
        root / "agent_invocations.sqlite",
        root / "children" / direct_child["child_execution_id"] / "agent_invocations.sqlite",
    ):
        with sqlite3.connect(agent_database) as connection:
            agent_counts_before.append(
                connection.execute("SELECT count(*) FROM invocations").fetchone()[0]
            )
    projection = project_d6_tree_status(
        snapshot,
        child_ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        agent_authority_json=authority_json,
        include_execution_evidence=True,
    )
    assert baseline_projection._execution_evidence is None
    assert projection.status == baseline_projection.status == "succeeded"
    assert projection.result == baseline_projection.result
    assert projection.agent_invocations == baseline_projection.agent_invocations
    assert projection._execution_evidence is not None
    invocations = projection._execution_evidence.agent_invocations
    assert len(invocations) == 2
    assert {item.node_identity.node_pointer for item in invocations} == {"/do/0/shared-agent"}
    assert {item.node_identity.iteration_vector for item in invocations} == {()}
    assert {item.node_identity.execution_id for item in invocations} == {
        run_id,
        direct_child["child_execution_id"],
    }
    assert {item.node_identity.workflow_id for item in invocations} == {
        snapshot.context.manifest.workflow_id,
        direct_child["child_workflow_id"],
    }
    assert all(item.result_status for item in invocations)
    assert all(item.created_ms > 0 for item in invocations)
    assert all(
        not hasattr(item, "result_json") and not hasattr(item, "prompt") for item in invocations
    )
    assert "Return a deterministic fake result." not in repr(projection._execution_evidence)
    agent_counts_after = []
    for agent_database in (
        root / "agent_invocations.sqlite",
        root / "children" / direct_child["child_execution_id"] / "agent_invocations.sqlite",
    ):
        with sqlite3.connect(agent_database) as connection:
            agent_counts_after.append(
                connection.execute("SELECT count(*) FROM invocations").fetchone()[0]
            )
    assert agent_counts_after == agent_counts_before
    assert projection.status == "succeeded"
    assert projection.result == {"accepted": True, "seen": 1}
    owned = list_d6_owned_agent_handles_v1(snapshot, child_ledger, authority_json)
    assert {item.execution_id for item in owned} == {run_id, direct_child["child_execution_id"]}
    assert len(owned) == 2
    assert all(
        item.target_context["provider"] == "codex"
        and item.target_context["target"] == "default"
        and item.target_context["workspace"] == manifest_value["workspace_root"]
        for item in owned
    )
    owned_by_invocation = {item.invocation_id: item.handle for item in owned}
    assert len(owned_by_invocation) == 2
    assert all(
        item.agent_thread_id == owned_by_invocation[item.invocation_id]["thread_id"]
        and item.agent_turn_id == owned_by_invocation[item.invocation_id]["turn_id"]
        and item.agent_state in {"completed", "failed", "interrupted", "timed_out"}
        for item in invocations
    )


def _d6_agent_task(name: str) -> dict[str, Any]:
    return {
        name: {
            "call": "codexbridge-agent",
            "with": {
                "operation": "invoke",
                "provider": "codex",
                "target": "default",
                "session": {"mode": "new"},
                "prompt": "Return a deterministic fake result.",
                "bindings": {},
                "options": {},
                "response": {"format": "text"},
                "wait": True,
            },
            "output": {"as": "${ $input }"},
        }
    }


def _d6_agent_graph_definitions(
    root_id: str,
    child_id: str,
    grandchild_id: str,
    *,
    child_agent: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    root_tasks: list[dict[str, Any]] = [
        _d6_agent_task("root-agent"),
        {
            "invoke-child": {
                "call": "codexbridge-workflow",
                "with": {
                    "definition_id": child_id,
                    "revision": 1,
                    "input": {"item": "${ .items[0] }"},
                },
            }
        },
        {"summary": {"set": {"accepted": "${ .accepted }", "seen": 1}}},
    ]
    child_tasks: list[dict[str, Any]] = []
    if child_agent:
        child_tasks.append(_d6_agent_task("child-agent"))
    child_tasks.extend(
        [
            {
                "invoke-grandchild": {
                    "call": "codexbridge-workflow",
                    "with": {
                        "definition_id": grandchild_id,
                        "revision": 1,
                        "input": {"item": "${ .item }"},
                    },
                }
            },
            {
                "return-grandchild": {
                    "set": {
                        "accepted": "${ .accepted }",
                        "item": "${ .item }",
                        "optional": "${ .optional }",
                    }
                }
            },
        ]
    )
    grandchild = _definition(
        GRANDCHILD_NAME,
        [
            {
                "result": {
                    "set": {
                        "accepted": True,
                        "item": "${ .item }",
                        "optional": "${ .optional }",
                    }
                }
            }
        ],
    )
    return (
        _definition(ROOT_NAME, root_tasks),
        _definition(CHILD_NAME, child_tasks),
        grandchild,
    )


def _write_d6_agent_authority(bootstrap_path: Path) -> str:
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    manifest = json.loads(bootstrap["manifest_json"])
    authority_json = canonical_json(
        {
            "version": 1,
            "root_run_id": manifest["run_id"],
            "root_workflow_id": manifest["workflow_id"],
            "root_request_digest": manifest["request_digest"],
            "graph_sha256": manifest["graph_sha256"],
            "workspace_root": manifest["workspace_root"],
            "allowed_roots": [manifest["workspace_root"]],
            "port": 18000,
        }
    )
    bootstrap["agent_authority_json"] = authority_json
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")
    return authority_json


def test_d6_agent_graph_requires_explicit_root_authority(tmp_path: Path) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=["alpha"],
        definition_factory=_d6_agent_graph_definitions,
    )
    root = Path(root_text)
    result = _run_worker(root_text, bootstrap_text, "start")
    assert result.returncode != 0
    assert _read_dbos_rows(root / "dbos.sqlite") == [(root_workflow_id, "ERROR", None)]
    assert _read_child_bindings(root / "child-invocations.sqlite") == []
    assert _read_operation_child_ids(root / "dbos.sqlite") == []
    assert not (root / "agent_invocations.sqlite").exists()


def test_d6_agent_authority_rejects_scope_overrides(tmp_path: Path) -> None:
    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=["alpha"],
        definition_factory=_d6_agent_graph_definitions,
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    authority_json = _write_d6_agent_authority(bootstrap_path)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
        root,
        bootstrap["manifest_json"],
        bootstrap["anchor_json"],
    )
    value = json.loads(authority_json)

    provider_override = {**value, "provider": "mock"}
    workspace_override = {
        **value,
        "workspace_root": str(root / "other-workspace"),
        "allowed_roots": [str(root / "other-workspace")],
    }
    target_override = {**value, "target": "alternate"}
    for override in (provider_override, workspace_override, target_override):
        with pytest.raises(D6AgentRuntimeError):
            verify_d6_agent_authority_v1(snapshot, canonical_json(override))


def test_d6_child_agent_request_digest_has_stable_golden_value() -> None:
    manifest = SimpleNamespace(request_digest="1" * 64, graph_sha256="2" * 64)
    binding = SimpleNamespace(
        child_execution_id="run-" + "3" * 32,
        child_workflow_id="44444444-4444-4444-8444-444444444444",
        invocation_sha256="5" * 64,
        binding_sha256="6" * 64,
        child_definition_id="77777777-7777-4777-8777-777777777777",
        child_definition_revision=2,
        child_source_sha256="8" * 64,
        child_contract_sha256="9" * 64,
        child_definition_binding_digest="a" * 64,
        normalized_input_sha256="b" * 64,
    )

    assert (
        d6_child_agent_request_digest_v1(manifest, binding)
        == "93b1ccb738a88e2edb3b4791a1b7b45456e8c85e3fdc92d46bea072f1b88126b"
    )


def test_d6_uncertain_agent_dispatch_is_not_retried_and_projects_uncertain(
    tmp_path: Path,
) -> None:
    _run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=["alpha"],
        definition_factory=lambda root_id, child_id, grandchild_id: _d6_agent_graph_definitions(
            root_id,
            child_id,
            grandchild_id,
            child_agent=False,
        ),
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    authority_json = _write_d6_agent_authority(bootstrap_path)
    fake_state_path = root / "fake-agent-state.sqlite"

    result = _run_worker(
        root_text,
        bootstrap_text,
        "start-agent-uncertain",
        agent_state_path=str(fake_state_path),
    )
    assert result.returncode != 0
    rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(rows) == 3
    assert next(row for row in rows if row[0] == root_workflow_id)[1] == "ERROR"
    with sqlite3.connect(root / "agent_invocations.sqlite") as connection:
        agent_row = connection.execute(
            "SELECT invocation_id, dispatch_state, result_json FROM invocations"
        ).fetchone()
    assert agent_row is not None
    result_value = json.loads(agent_row[2])
    assert agent_row[1] == "MAYBE_SENT"
    assert result_value["status"] == "UNKNOWN"
    with sqlite3.connect(fake_state_path) as connection:
        assert connection.execute("SELECT count(*) FROM dispatch_attempts").fetchone()[0] == 1
        observation_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations'"
        ).fetchone()
        assert observation_table is None

    snapshot, child_ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
    projection = project_d6_tree_status(
        snapshot,
        child_ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        agent_authority_json=authority_json,
    )
    assert projection.status == "needs_reconciliation"
    assert projection.result is None
    with pytest.raises(D6AgentRuntimeError):
        list_d6_owned_agent_handles_v1(snapshot, child_ledger, authority_json)


def test_live_d6_agent_preflight_projects_running_until_dispatch_begins(tmp_path: Path) -> None:
    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=["alpha"],
        definition_factory=_d6_agent_graph_definitions,
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    authority_json = _write_d6_agent_authority(bootstrap_path)
    fake_state_path = root / "fake-agent-state.sqlite"
    gate_directory = tmp_path / "preflight-gate"
    repository_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    paths = [str(repository_root / "src")]
    inherited_path = environment.get("PYTHONPATH")
    if inherited_path:
        paths.append(inherited_path)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    process = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("d6_i3a_native_child_worker.py")),
            "start-agent-blocked",
            root_text,
            bootstrap_text,
            str(fake_state_path),
            str(gate_directory),
        ],
        cwd=repository_root,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    entered = gate_directory / "preflight-entered"
    deadline = time.monotonic() + 30
    try:
        while not entered.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert entered.is_file(), "fake provider preflight did not reach the barrier"
        snapshot, child_ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
        projection = project_d6_tree_status(
            snapshot,
            child_ledger,
            root / "dbos.sqlite",
            D6RootWorkerObservationV1(ownership_verified=True, alive=True),
            agent_authority_json=authority_json,
        )
        assert projection.status == "running"
        assert projection.result is None
        with sqlite3.connect(root / "agent_invocations.sqlite") as connection:
            assert connection.execute(
                "SELECT dispatch_state, result_json FROM invocations"
            ).fetchone() == ("PREPARED", None)
    finally:
        gate_directory.mkdir(parents=True, exist_ok=True)
        (gate_directory / "release-preflight").write_text("release", encoding="ascii")
        stdout, stderr = process.communicate(timeout=120)
    assert process.returncode == 0, stdout + stderr


def test_live_d6_agent_poll_projects_running_after_accepted_dispatch(tmp_path: Path) -> None:
    _run_id, _root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=["alpha"],
        definition_factory=_d6_agent_graph_definitions,
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    authority_json = _write_d6_agent_authority(bootstrap_path)
    fake_state_path = root / "fake-agent-state.sqlite"
    gate_directory = tmp_path / "observation-gate"
    repository_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    paths = [str(repository_root / "src")]
    inherited_path = environment.get("PYTHONPATH")
    if inherited_path:
        paths.append(inherited_path)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    process = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("d6_i3a_native_child_worker.py")),
            "start-agent-observe-blocked",
            root_text,
            bootstrap_text,
            str(fake_state_path),
            str(gate_directory),
        ],
        cwd=repository_root,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    entered = gate_directory / "observation-entered"
    deadline = time.monotonic() + 30
    try:
        while not entered.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert entered.is_file(), "fake provider observation did not reach the barrier"
        snapshot, child_ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
        projection = project_d6_tree_status(
            snapshot,
            child_ledger,
            root / "dbos.sqlite",
            D6RootWorkerObservationV1(ownership_verified=True, alive=True),
            agent_authority_json=authority_json,
            include_execution_evidence=True,
        )
        assert projection.status == "running"
        assert projection.result is None
        assert projection._execution_evidence is not None
        active_invocations = projection._execution_evidence.agent_invocations
        assert len(active_invocations) == 1
        active = active_invocations[0]
        assert active.dispatch_state == "ACCEPTED"
        assert active.agent_thread_id is not None
        assert active.agent_turn_id is not None
        assert active.agent_state == "in_progress"
        active_owned = list_d6_owned_agent_handles_v1(snapshot, child_ledger, authority_json)
        assert len(active_owned) == 1
        assert active.agent_thread_id == active_owned[0].handle["thread_id"]
        assert active.agent_turn_id == active_owned[0].handle["turn_id"]
        with sqlite3.connect(root / "agent_invocations.sqlite") as connection:
            assert connection.execute(
                "SELECT operation, dispatch_state, result_json FROM invocations"
            ).fetchone() == ("invoke", "ACCEPTED", None)
    finally:
        gate_directory.mkdir(parents=True, exist_ok=True)
        (gate_directory / "release-observation").write_text("release", encoding="ascii")
        stdout, stderr = process.communicate(timeout=120)
    assert process.returncode == 0, stdout + stderr
    with sqlite3.connect(fake_state_path) as connection:
        assert connection.execute("SELECT count(*) FROM dispatch_attempts").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 2


def test_d6_agent_dispatch_receipt_recovers_without_duplicate_dispatch(tmp_path: Path) -> None:
    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run",
        root_items=["alpha"],
        definition_factory=_d6_agent_graph_definitions,
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    authority_json = _write_d6_agent_authority(bootstrap_path)
    fake_state_path = root / "fake-agent-state.sqlite"

    crashed = _run_worker(
        root_text,
        bootstrap_text,
        "start-agent-crash-after-receipt",
        agent_state_path=str(fake_state_path),
    )
    assert crashed.returncode == 86, crashed.stdout + crashed.stderr
    before_rows = _read_dbos_rows(root / "dbos.sqlite")
    assert before_rows == [(root_workflow_id, "PENDING", None)]
    with sqlite3.connect(root / "agent_invocations.sqlite") as connection:
        before = connection.execute(
            "SELECT invocation_id, client_request_id, dispatch_state, "
            "dispatch_receipt_json, result_json FROM invocations"
        ).fetchone()
    assert before is not None
    assert before[2] == "ACCEPTED" and before[3] is not None and before[4] is None
    with sqlite3.connect(fake_state_path) as connection:
        assert connection.execute("SELECT count(*) FROM dispatch_attempts").fetchone()[0] == 1

    recovered = _run_worker(
        root_text,
        bootstrap_text,
        "recover-agent",
        agent_state_path=str(fake_state_path),
    )
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == {"accepted": True, "seen": 1}
    assert len(_read_dbos_rows(root / "dbos.sqlite")) == 3
    assert all(row[1] == "SUCCESS" for row in _read_dbos_rows(root / "dbos.sqlite"))
    with sqlite3.connect(root / "agent_invocations.sqlite") as connection:
        after = connection.execute(
            "SELECT invocation_id, client_request_id, dispatch_state, result_json FROM invocations"
        ).fetchall()
    root_after = next(row for row in after if row[0] == before[0])
    assert root_after[1] == before[1] and root_after[2] == "ACCEPTED"
    assert json.loads(root_after[3])["status"] == "SUCCEEDED"
    with sqlite3.connect(fake_state_path) as connection:
        assert connection.execute("SELECT count(*) FROM dispatch_attempts").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM dispatches").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 2
        attempts = connection.execute(
            "SELECT client_request_id, count(*) FROM dispatch_attempts "
            "GROUP BY client_request_id ORDER BY client_request_id"
        ).fetchall()
    assert len(attempts) == 2 and all(count == 1 for _, count in attempts)
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    assert len(bindings) == 2
    snapshot, child_ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
    projection = project_d6_tree_status(
        snapshot,
        child_ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        agent_authority_json=authority_json,
    )
    assert projection.status == "succeeded"
    assert len(list_d6_owned_agent_handles_v1(snapshot, child_ledger, authority_json)) == 2


def test_d5_root_and_child_scopes_call_agents_with_fake_provider(tmp_path: Path) -> None:
    def agent_task(name: str, label: str, expression: str) -> dict[str, Any]:
        return {
            name: {
                "call": "codexbridge-agent",
                "with": {
                    "operation": "invoke",
                    "provider": "codex",
                    "target": "default",
                    "session": {"mode": "new"},
                    "prompt": f"{label}-{{{{value}}}}",
                    "bindings": {"value": {"from": expression, "format": "text"}},
                    "options": {},
                    "response": {"format": "text"},
                    "wait": True,
                },
                "output": {"as": "${ $input }"},
            }
        }

    def definitions(
        root_id: str, child_id: str, grandchild_id: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        root, child, grandchild = _d5_loop_call_fixture(root_id, child_id, grandchild_id)
        root_loop_body = root["do"][2]["repeat-loop"]["do"]
        root_loop_body.insert(
            1,
            agent_task(
                "root-loop-agent",
                "root",
                '${ $cbvars.scopes["/do/2/repeat-loop"]["loop-count"] | tostring }',
            ),
        )
        child_loop_body = child["do"][2]["child-loop"]["do"]
        child_loop_body.insert(
            4,
            agent_task("child-loop-agent", "child", "${ $inner | tostring }"),
        )
        return root, child, grandchild

    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d5-agent-run",
        with_variables=True,
        definition_factory=definitions,
        contract_overrides=_d5_loop_call_contracts(),
        root_input_override={"items": ["NG", "OK"]},
    )
    root = Path(root_text)
    bootstrap_path = Path(bootstrap_text)
    bootstrap = json.loads(bootstrap_path.read_text(encoding="utf-8"))
    manifest_value = json.loads(bootstrap["manifest_json"])
    authority_json = canonical_json(
        {
            "version": 1,
            "root_run_id": manifest_value["run_id"],
            "root_workflow_id": manifest_value["workflow_id"],
            "root_request_digest": manifest_value["request_digest"],
            "graph_sha256": manifest_value["graph_sha256"],
            "workspace_root": manifest_value["workspace_root"],
            "allowed_roots": [manifest_value["workspace_root"]],
            "port": 18000,
        }
    )
    bootstrap["agent_authority_json"] = authority_json
    bootstrap_path.write_text(canonical_json(bootstrap), encoding="utf-8")
    fake_state_path = str(root / "fake-agent-state.sqlite")

    result = _run_worker(
        root_text,
        bootstrap_text,
        "start-agent",
        agent_state_path=fake_state_path,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    result_line = next(
        line for line in result.stdout.splitlines() if line.startswith("D6_I3A_RESULT=")
    )
    assert json.loads(result_line.partition("=")[2]) == {"accepted": True, "seen": 2}
    dbos_rows = _read_dbos_rows(root / "dbos.sqlite")
    assert len(dbos_rows) == 5
    assert {row[1] for row in dbos_rows} == {"SUCCESS"}
    bindings = _read_child_bindings(root / "child-invocations.sqlite")
    root_children = [item for item in bindings if item["parent_execution_id"] == run_id]
    assert len(root_children) == 2
    assert len(bindings) == 4

    with sqlite3.connect(root / "agent_invocations.sqlite") as connection:
        root_records = connection.execute(
            "SELECT iteration_json, dispatch_state FROM invocations ORDER BY iteration_json"
        ).fetchall()
    assert root_records == [("[0]", "ACCEPTED"), ("[1]", "ACCEPTED")]
    for binding in root_children:
        with sqlite3.connect(
            root / "children" / binding["child_execution_id"] / "agent_invocations.sqlite"
        ) as connection:
            child_records = connection.execute(
                "SELECT iteration_json, dispatch_state FROM invocations"
            ).fetchall()
        assert child_records == [("[1]", "ACCEPTED")]
    with sqlite3.connect(fake_state_path) as connection:
        assert connection.execute("SELECT count(*) FROM dispatches").fetchone()[0] == 4
        assert connection.execute("SELECT count(*) FROM observations").fetchone()[0] == 4
        prompts = sorted(row[0] for row in connection.execute("SELECT prompt FROM dispatches"))
    assert prompts == ["child-1", "child-1", "root-1", "root-2"]

    snapshot, child_ledger = _reopen_snapshot_and_ledger(root, bootstrap_path)
    projection = project_d6_tree_status(
        snapshot,
        child_ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        agent_authority_json=authority_json,
    )
    assert projection.status == "succeeded"
    assert projection.result == {"accepted": True, "seen": 2}
    assert len(list_d6_owned_agent_handles_v1(snapshot, child_ledger, authority_json)) == 4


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
    attempts, events = _read_d6_node_observation_rows(Path(root_text))
    assert len(attempts) == 3
    for attempt in attempts:
        attempt_events = [row for row in events if row[1] == attempt[0]]
        assert attempt_events[0][3] == "attempt_started"
        assert attempt_events[-1][3] == "attempt_raised"
        assert all(row[2] == index for index, row in enumerate(attempt_events, start=1))
    child_call_failures = [row for row in events if row[3] == "task_failed" and row[7] == "call"]
    assert child_call_failures
    assert all(row[8] == "operation" for row in child_call_failures)
    for failed in child_call_failures:
        assert not any(
            completed[1] == failed[1]
            and completed[3] == "task_completed"
            and completed[4] == failed[4]
            and completed[6] == failed[6]
            for completed in events
        )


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


def test_d6_pure_operation_failure_has_safe_reason_and_unknown_stays_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import d6_native_executor
    from codex_bridge.workflows.service import _STRICT_TERMINAL_REASON_CODES
    from codex_bridge.workflows.worker import _strict_failure_reason

    contract = compile_contract(_contract(kind="root"))
    execution_identity_json = canonical_json({"contract_sha256": contract.contract_sha256})
    arguments = (
        execution_identity_json,
        "a" * 64,
        "/do/0",
        [],
        "bad operation",
        "for",
        canonical_json({"for": {"in": "."}}),
        {"private_input": "private-sentinel"},
        {},
        contract.contract_json_canonical,
    )

    with pytest.raises(D6NativeExecutionError) as captured:
        _pure_action_step_body(*arguments)
    error = captured.value
    assert error.reason_code == "strict_operation_failed"
    assert error.code == "strict_operation_failed"
    assert "strict_operation_failed" in _STRICT_TERMINAL_REASON_CODES
    assert d6_native_execution_reason(error) == "strict_operation_failed"
    assert _strict_failure_reason(error) == "strict_operation_failed"
    from dbos._serialization import (
        DBOSPortableJSONSerializer,
        deserialize_exception,
        serialize_exception,
    )

    serializer = DBOSPortableJSONSerializer()
    encoded_error, serialization = serialize_exception(error, serializer.name(), serializer)
    portable_error = deserialize_exception(encoded_error, serialization, serializer)
    assert _strict_failure_reason(portable_error) == "strict_operation_failed"
    assert "private-sentinel" not in str(portable_error)
    assert (
        _strict_failure_reason(
            SimpleNamespace(name="D6NativeExecutionError", code="strict_operation_failed")
        )
        == "strict_operation_failed"
    )
    assert (
        _strict_failure_reason(
            SimpleNamespace(name="D6NativeExecutionError", code={"untrusted": "value"})
        )
        == "strict_execution_uncertain"
    )
    assert "private-sentinel" not in str(error)

    def unknown_failure(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("private-sentinel")

    monkeypatch.setattr(d6_native_executor, "compute_task_action", unknown_failure)
    with pytest.raises(D6NativeExecutionError) as unknown_captured:
        _pure_action_step_body(*arguments)
    unknown = unknown_captured.value
    assert unknown.reason_code is None
    assert _strict_failure_reason(unknown) == "strict_execution_uncertain"
    assert "private-sentinel" not in str(unknown)


def test_d5_loop_child_graph_recovers_after_child_receipt_before_parent_loop_finishes(
    tmp_path: Path,
) -> None:
    from codex_bridge.workflows.execution_checkpoints import ExecutionCheckpointStore
    from codex_bridge.workflows.strict_executor import (
        _d6_execution_checkpoint_binding,
        _initialize_d6_execution_checkpoint_store,
    )

    run_id, root_workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "d5-run",
        with_variables=True,
        definition_factory=_d5_loop_call_fixture,
        contract_overrides=_d5_loop_call_contracts(),
        root_input_override={"items": ["NG", "OK"]},
    )
    root = Path(root_text)
    bootstrap = json.loads(Path(bootstrap_text).read_text(encoding="utf-8"))
    snapshot = D6PinnedRevisionSnapshot.reopen_from_binding(
        root,
        bootstrap["manifest_json"],
        bootstrap["anchor_json"],
    )
    manifest = snapshot.context.manifest
    assert _initialize_d6_execution_checkpoint_store(root, manifest)
    root_checkpoint_binding = _d6_execution_checkpoint_binding(manifest)
    assert root_checkpoint_binding.run_id == run_id
    assert root_checkpoint_binding.workflow_id == root_workflow_id
    assert root_checkpoint_binding.execution_id == run_id
    assert root_checkpoint_binding.definition_id == manifest.definition_id
    assert root_checkpoint_binding.definition_revision == manifest.definition_revision
    assert root_checkpoint_binding.normalized_input_sha256 == manifest.normalized_input_sha256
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
    root_store = ExecutionCheckpointStore.open_read_only(root, root_checkpoint_binding)
    root_checkpoints_before = root_store.list_checkpoints(limit=1000)
    root_checkpoint_rows_before = {
        (record.invocation.invocation_id, record.kind): (
            record.checkpoint_sha256,
            record.evidence_refs,
        )
        for record in root_checkpoints_before
    }
    bindings_before = _read_child_bindings(root / "child-invocations.sqlite")
    child_identity_before = {
        (
            binding["parent_execution_id"],
            binding["node_pointer"],
            tuple(binding["iteration_vector"]),
        ): (
            binding["invocation_sha256"],
            binding["child_execution_id"],
            binding["child_workflow_id"],
        )
        for binding in bindings_before
    }
    assert len(child_identity_before) == len(bindings_before)
    interrupted_child_ids = {
        workflow_id
        for workflow_id, _status, _parent in interrupted_rows
        if workflow_id != root_workflow_id
    }
    attempts_before, events_before = _read_d6_node_observation_rows(root)
    root_attempts_before = [row for row in attempts_before if row[1] == run_id]
    assert len(root_attempts_before) == 1
    first_root_attempt_id = root_attempts_before[0][0]
    first_root_events = [row for row in events_before if row[1] == first_root_attempt_id]
    assert first_root_events[0][3] == "attempt_started"
    assert first_root_events[-1][3] not in {"attempt_returned", "attempt_raised"}
    assert any(row[5] == "[0]" for row in first_root_events if row[3] == "task_started")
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
    assert len({workflow_id for workflow_id, _status, _parent in rows}) == len(rows)
    assert all(status == "SUCCESS" for _workflow_id, status, _parent in rows)
    dbos_by_id = {workflow_id: (status, parent) for workflow_id, status, parent in rows}
    assert interrupted_child_ids <= dbos_by_id.keys()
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
    child_identity_after = {
        (
            binding["parent_execution_id"],
            binding["node_pointer"],
            tuple(binding["iteration_vector"]),
        ): (
            binding["invocation_sha256"],
            binding["child_execution_id"],
            binding["child_workflow_id"],
        )
        for binding in bindings
    }
    assert len(child_identity_after) == len(bindings)
    assert all(child_identity_after[key] == value for key, value in child_identity_before.items())
    child_ledger = ChildInvocationLedgerV2(root, snapshot.context)
    for raw_binding in bindings:
        binding = child_ledger.read_child_record(raw_binding["invocation_sha256"]).binding
        child_directory = root / "children" / binding.child_execution_id
        child_checkpoint_binding = _d6_execution_checkpoint_binding(manifest, binding)
        child_store = ExecutionCheckpointStore.open_read_only(
            child_directory,
            child_checkpoint_binding,
        )
        persisted_binding = child_store.read_binding()
        assert persisted_binding.run_id == run_id
        assert persisted_binding.execution_id == binding.child_execution_id
        assert persisted_binding.workflow_id == binding.child_workflow_id
        assert persisted_binding.definition_id == binding.child_definition_id
        assert persisted_binding.definition_revision == binding.child_definition_revision
        assert persisted_binding.normalized_input_sha256 == binding.normalized_input_sha256
        assert dbos_by_id[binding.child_workflow_id] == (
            "SUCCESS",
            binding.parent_workflow_id,
        )
        child_records = child_store.list_checkpoints(limit=1000)
        assert child_records
        assert all(
            record.invocation.execution_id == binding.child_execution_id for record in child_records
        )

    root_checkpoints_after = ExecutionCheckpointStore.open_read_only(
        root,
        root_checkpoint_binding,
    ).list_checkpoints(limit=1000)
    root_checkpoint_rows_after = {
        (record.invocation.invocation_id, record.kind): (
            record.checkpoint_sha256,
            record.evidence_refs,
        )
        for record in root_checkpoints_after
    }
    assert len(root_checkpoint_rows_after) == len(root_checkpoints_after)
    assert all(
        root_checkpoint_rows_after[identity] == value
        for identity, value in root_checkpoint_rows_before.items()
    )
    attempts_after, events_after = _read_d6_node_observation_rows(root)
    root_attempts_after = [row for row in attempts_after if row[1] == run_id]
    assert len(root_attempts_after) == 2
    assert root_attempts_after[0][0] == first_root_attempt_id
    assert root_attempts_after[1][0] != first_root_attempt_id
    assert attempts_after[: len(attempts_before)] == attempts_before
    assert events_after[: len(events_before)] == events_before
    second_root_events = [row for row in events_after if row[1] == root_attempts_after[1][0]]
    assert second_root_events[-1][3] == "attempt_returned"
    assert {row[5] for row in second_root_events if row[3] == "task_started"} >= {"[0]", "[1]"}
    with sqlite3.connect(root / "d6-node-observations.sqlite") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
    root_loop_events = [row for row in second_root_events if row[4] == "/do/2/repeat-loop"]
    assert [row[3] for row in root_loop_events if row[3].startswith("iteration_")] == [
        "iteration_started",
        "iteration_completed",
        "iteration_started",
        "iteration_controlled",
    ]
    assert [row[5] for row in root_loop_events if row[3] == "iteration_started"] == [
        "[0]",
        "[1]",
    ]
    assert next(row for row in root_loop_events if row[3] == "iteration_controlled")[5] == "[1]"
    assert all(
        row[6] == 3 and row[13] == "while"
        for row in root_loop_events
        if row[3].startswith("iteration_")
    )
    controlled_root_iteration = next(
        row for row in root_loop_events if row[3] == "iteration_controlled"
    )
    assert controlled_root_iteration[14:18] == (
        "break",
        "/do/2/repeat-loop",
        None,
        0,
    )
    root_termination = next(row for row in root_loop_events if row[3] == "loop_terminated")
    assert (root_termination[13], root_termination[16], root_termination[14:16]) == (
        "while",
        "break",
        ("break", "/do/2/repeat-loop"),
    )
    root_break_control = next(row for row in second_root_events if row[3] == "task_controlled")
    assert (root_break_control[4], root_break_control[14:18]) == (
        "/do/2/repeat-loop/do/5/break-now",
        ("break", "/do/2/repeat-loop", None, 0),
    )
    first_root_call = next(item for item in root_calls if item["iteration_vector"] == [0])
    first_child_attempt = next(
        row for row in attempts_after if row[1] == first_root_call["child_execution_id"]
    )
    first_child_events = [row for row in events_after if row[1] == first_child_attempt[0]]
    assert any(
        row[3] == "task_started" and row[4].startswith("/do/0/") and row[5] == "[]"
        for row in first_child_events
    )
    assert any(
        row[3] == "task_started" and row[4].startswith("/do/2/child-loop/do/") and row[5] == "[0]"
        for row in first_child_events
    )
    assert all(row[5] != "[0,0]" for row in first_child_events if row[5] is not None)
    child_controlled_iteration = next(
        row
        for row in first_child_events
        if row[3] == "iteration_controlled" and row[4] == "/do/2/child-loop"
    )
    assert (child_controlled_iteration[5], child_controlled_iteration[13:18]) == (
        "[0]",
        ("for", "continue", "/do/2/child-loop", None, 0),
    )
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

    journal_path = root / "d6-node-observations.sqlite"
    journal_digest_before = hashlib.sha256(journal_path.read_bytes()).digest()
    sidecar_bytes_before = {
        path.name: path.read_bytes() for path in root.glob(f"{journal_path.name}-*")
    }
    evidence_projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        include_execution_evidence=True,
    )
    assert evidence_projection.status == projection.status
    assert evidence_projection.result == projection.result
    assert evidence_projection._execution_evidence is not None
    node_journal = evidence_projection._execution_evidence.node_observations
    assert node_journal is not None
    journal_summary = node_journal.summary
    assert journal_summary.schema_version == 2
    assert journal_summary.coverage == "partial"
    assert journal_summary.observed_attempt_count == 6
    assert journal_summary.observed_attempt_count == len(attempts_after)
    assert journal_summary.accepted_attempt_count == len(attempts_after)
    assert journal_summary.excluded_attempt_count == 0
    assert journal_summary.observed_event_count == 121
    assert journal_summary.observed_event_count == len(events_after)
    assert journal_summary.accepted_event_count == len(events_after)
    assert journal_summary.excluded_event_count == 0
    assert journal_summary.open_attempt_count == 1
    assert {item.state for item in node_journal.attempts} >= {
        "open",
        "observed_returned",
    }
    assert {event.kind for event in node_journal.events} >= {
        "attempt_started",
        "attempt_returned",
        "branch_selected",
        "iteration_started",
        "iteration_controlled",
        "loop_terminated",
        "task_controlled",
    }
    assert {
        event.node_identity.execution_id
        for event in node_journal.events
        if event.node_identity is not None
    } == {row[1] for row in attempts_after}
    from starlette.applications import Starlette

    from codex_bridge.config import BridgeConfig
    from codex_bridge.server import create_app
    from codex_bridge.workflows.api import create_workflow_routes
    from codex_bridge.workflows.d6_execution_projection import (
        project_d6_events_v2,
        project_d6_tasks_v2,
    )
    from codex_bridge.workflows.task_projection import _attach_snapshot_version

    manifest = snapshot.context.manifest
    task_wire = project_d6_tasks_v2(
        {
            "schema_version": 1,
            "workflow_id": manifest.workflow_id,
            "run_id": manifest.run_id,
            "workflow_status": "succeeded",
            "coverage": "partial",
            "coverage_reason": "workflow_not_confirmed",
            "nodes": [],
            "edges": [],
            "counts": {"nodes": 0, "edges": 0, "executions": 0},
            "truncated": False,
            "latest_event_id": 0,
        },
        manifest=manifest,
        evidence=evidence_projection._execution_evidence,
    )
    assert task_wire["schema_version"] == 2
    assert task_wire["record_counts"]["attempts"]["total"] == len(attempts_after)
    root_wire_attempts = [
        item for item in task_wire["attempts"] if item["identity"]["execution_id"] == run_id
    ]
    assert len(root_wire_attempts) == 2
    assert root_wire_attempts[0]["attempt_id"] != root_wire_attempts[1]["attempt_id"]
    first_wire_page = project_d6_events_v2(
        {"workflow_id": manifest.workflow_id, "run_id": run_id},
        evidence_projection._execution_evidence,
        after_id=0,
        limit=37,
    )
    wire_events = list(first_wire_page["events"])
    wire_cursor = first_wire_page["next_after_id"]
    wire_page = first_wire_page
    wire_page_count = 1
    while wire_page["has_more"]:
        wire_page = project_d6_events_v2(
            {"workflow_id": manifest.workflow_id, "run_id": run_id},
            evidence_projection._execution_evidence,
            after_id=wire_cursor,
            limit=37,
        )
        assert wire_page["events"]
        assert wire_page["next_after_id"] > wire_cursor
        wire_events.extend(wire_page["events"])
        wire_cursor = wire_page["next_after_id"]
        wire_page_count += 1
    assert wire_page_count == 4
    assert len(wire_events) == journal_summary.accepted_event_count
    assert len({item["event_id"] for item in wire_events}) == len(wire_events)
    assert {
        item["attempt_id"]
        for item in wire_events
        if item["kind"] == "attempt_started" and item["scope"]["execution_id"] == run_id
    } == {item["attempt_id"] for item in root_wire_attempts}
    assert len(wire_events) == 121

    task_wire = _attach_snapshot_version(
        task_wire,
        SimpleNamespace(status="succeeded", worker_state="completed"),
        None,
        (),
    )
    recovered_evidence = evidence_projection._execution_evidence

    class RecoveryProjectionService:
        async def get_workflow_tasks(
            self, workflow_id: str, *, projection_version: int = 1
        ) -> dict[str, Any]:
            assert workflow_id == manifest.workflow_id
            assert projection_version == 2
            return task_wire

        async def get_workflow_task_events(
            self,
            workflow_id: str,
            *,
            after_id: int = 0,
            limit: int = 100,
            projection_version: int = 1,
        ) -> dict[str, Any]:
            assert workflow_id == manifest.workflow_id
            assert projection_version == 2
            return project_d6_events_v2(
                {"workflow_id": manifest.workflow_id, "run_id": manifest.run_id},
                recovered_evidence,
                after_id=after_id,
                limit=limit,
            )

    service = RecoveryProjectionService()
    auth_token = "isolated-recovery-projection-test-token"
    http_app = Starlette(
        routes=create_workflow_routes(
            service,  # type: ignore[arg-type]
            token=auth_token,
            ui_port=18001,
            authorize=lambda _request, _token: True,
            ready=lambda: True,
        )
    )
    mcp_config = replace(
        BridgeConfig.from_sources(
            explicit_allowed_roots=(str(tmp_path),),
            environ={},
            config_data={},
        ),
        workflow_mcp_permissions=("read",),
    )

    class RecoveryRuntime:
        def __init__(self) -> None:
            self.bridge = SimpleNamespace()
            self.workflow_service = service

        async def start(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    mcp_app = create_app(mcp_config, runtime_factory=lambda _config: RecoveryRuntime())

    @asynccontextmanager
    async def mcp_client() -> AsyncIterator[ClientSession]:
        async with mcp_app.router.lifespan_context(mcp_app):
            lowlevel = mcp_app.state.mcp_lowlevel_server
            client_send, client_receive = anyio.create_memory_object_stream(0)
            server_send, server_receive = anyio.create_memory_object_stream(0)
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(
                    lowlevel.run,
                    client_receive,
                    server_send,
                    lowlevel.create_initialization_options(),
                )
                try:
                    async with ClientSession(server_receive, client_send) as client:
                        await client.initialize()
                        yield client
                finally:
                    task_group.cancel_scope.cancel()

    async def verify_recovery_transports() -> None:
        from codex_bridge.console.workflow_execution_projection import (
            normalize_execution_events_page,
            normalize_execution_snapshot,
        )

        execution_snapshot = normalize_execution_snapshot(manifest.workflow_id, task_wire)
        assert execution_snapshot is not None
        assert len(execution_snapshot.attempts) == 6
        assert execution_snapshot.journal_summary.accepted_event_count == 121
        headers = {"authorization": f"Bearer {auth_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=http_app, client=("127.0.0.1", 1234)),
            base_url="http://localhost",
        ) as http_client:
            tasks_response = await http_client.get(
                f"/ui-api/control/workflows/{manifest.workflow_id}/tasks?projection_version=2",
                headers=headers,
            )
            assert tasks_response.status_code == 200
            http_tasks = tasks_response.json()
            http_events: list[dict[str, Any]] = []
            cursor = 0
            page_count = 0
            for _ in range(10):
                response = await http_client.get(
                    f"/ui-api/control/workflows/{manifest.workflow_id}/task-events",
                    params={"projection_version": 2, "after_id": cursor, "limit": 37},
                    headers=headers,
                )
                assert response.status_code == 200
                page = response.json()
                assert page["journal_summary"]["accepted_event_count"] == 121
                parsed_page = normalize_execution_events_page(execution_snapshot, cursor, page)
                assert parsed_page is not None
                assert len(parsed_page.events) == len(page["events"])
                http_events.extend(page["events"])
                page_count += 1
                if not page["has_more"]:
                    break
                assert page["next_after_id"] > cursor
                cursor = page["next_after_id"]
            else:
                raise AssertionError("HTTP pagination did not terminate")
            assert page_count == 4
            assert len(http_events) == 121
            assert page["next_after_id"] == 121

        async with mcp_client() as client:
            tasks_result = await client.call_tool(
                "workflow_run_tasks",
                {"workflow_id": manifest.workflow_id, "projection_version": 2},
            )
            assert not tasks_result.is_error
            assert tasks_result.structured_content == http_tasks
            mcp_events: list[dict[str, Any]] = []
            cursor = 0
            page_count = 0
            for _ in range(10):
                result = await client.call_tool(
                    "workflow_run_events",
                    {
                        "workflow_id": manifest.workflow_id,
                        "projection_version": 2,
                        "after_id": cursor,
                        "limit": 37,
                    },
                )
                assert not result.is_error
                page = result.structured_content
                assert page is not None
                assert page["journal_summary"]["accepted_event_count"] == 121
                mcp_events.extend(page["events"])
                page_count += 1
                if not page["has_more"]:
                    break
                assert page["next_after_id"] > cursor
                cursor = page["next_after_id"]
            else:
                raise AssertionError("MCP pagination did not terminate")
            assert page_count == 4
            assert mcp_events == http_events
            assert len(mcp_events) == 121

    asyncio.run(verify_recovery_transports())
    assert all(
        event.node_identity is not None and event.task_ordinal is not None
        for event in node_journal.events
        if event.kind not in {"attempt_started", "attempt_returned", "attempt_raised"}
    )
    root_loop_iterations = [
        (event.kind, event.node_identity.iteration_vector)
        for event in node_journal.events
        if event.node_identity is not None
        and event.node_identity.execution_id == run_id
        and event.attempt_id == root_attempts_after[1][0]
        and event.node_identity.node_pointer == "/do/2/repeat-loop"
        and event.kind in {"iteration_started", "iteration_controlled"}
    ]
    assert root_loop_iterations == [
        ("iteration_started", (0,)),
        ("iteration_started", (1,)),
        ("iteration_controlled", (1,)),
    ]
    child_loop_starts = [
        event.node_identity
        for event in node_journal.events
        if event.node_identity is not None
        and event.node_identity.execution_id != run_id
        and event.node_identity.node_pointer == "/do/2/child-loop"
        and event.kind == "iteration_started"
    ]
    assert len(child_loop_starts) >= 4
    assert {item.iteration_vector for item in child_loop_starts} == {(0,), (1,)}
    assert len({item.execution_id for item in child_loop_starts}) >= 2
    assert hashlib.sha256(journal_path.read_bytes()).digest() == journal_digest_before
    assert {
        path.name: path.read_bytes() for path in root.glob(f"{journal_path.name}-*")
    } == sidecar_bytes_before

    child_attempt_id = next(row[0] for row in attempts_after if row[1] != run_id)
    with sqlite3.connect(journal_path) as connection:
        trigger_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='attempts_append_only_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER attempts_append_only_update")
        connection.execute(
            "UPDATE attempts SET binding_digest=? WHERE attempt_id=?",
            ("f" * 64, child_attempt_id),
        )
        connection.execute(trigger_sql)
        connection.commit()
    after_tamper_projection = project_d6_tree_status(
        snapshot,
        ledger,
        root / "dbos.sqlite",
        D6RootWorkerObservationV1(ownership_verified=True, alive=False),
        include_execution_evidence=True,
    )
    assert after_tamper_projection.status == projection.status
    assert after_tamper_projection.result == projection.result
    assert after_tamper_projection._execution_evidence is not None
    tampered_journal = after_tamper_projection._execution_evidence.node_observations
    assert tampered_journal is not None
    assert tampered_journal.summary.coverage == "partial"
    assert tampered_journal.summary.accepted_attempt_count == len(attempts_after) - 1
    assert tampered_journal.summary.excluded_attempt_count == 1
    assert "invalid_attempt" in tampered_journal.summary.reason_codes
