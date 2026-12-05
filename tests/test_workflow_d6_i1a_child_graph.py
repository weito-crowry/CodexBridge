from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import replace
from typing import Any

import pytest
import yaml

from codex_bridge.workflows.contracts import (
    DRAFT_2020_12,
    canonical_json,
    compile_contract,
    sha256_json,
)
from codex_bridge.workflows.interpreter import OwsError, validate_workflow
from codex_bridge.workflows.strict_definitions import (
    DefinitionInvalid,
    StrictDefinitionRevision,
    StrictWorkflowDefinitionStore,
    _contract_binding,
)

ROOT_ID = "11111111-1111-4111-8111-11111111111a"
ALPHA_ID = "22222222-2222-4222-8222-22222222222a"
BETA_ID = "33333333-3333-4333-8333-33333333333b"
GAMMA_ID = "44444444-4444-4444-8444-44444444444c"


def _contract() -> dict[str, Any]:
    schema = {
        "$schema": DRAFT_2020_12,
        "type": "object",
        "additionalProperties": False,
    }
    return {
        "contract_version": 1,
        "input_schema": schema,
        "output_schema": schema,
        "variables": [],
    }


def _definition(tasks: list[dict[str, Any]], *, name: str) -> dict[str, Any]:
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


def _revision(
    definition_id: str,
    definition: dict[str, Any],
    *,
    revision: int = 1,
    max_live_codex_jobs: int = 1,
    strict: bool = True,
    contract_raw: dict[str, Any] | None = None,
) -> StrictDefinitionRevision:
    source_yaml = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True)
    source_sha256 = hashlib.sha256(source_yaml.encode("utf-8")).hexdigest()
    canonical_sha256 = hashlib.sha256(
        (canonical_json(definition) + "\n").encode("utf-8")
    ).hexdigest()
    compiled = compile_contract(contract_raw or _contract()) if strict else None
    contract_sha256, binding_digest = (
        _contract_binding(
            definition_id,
            revision,
            source_sha256,
            canonical_sha256,
            max_live_codex_jobs,
            compiled,
        )
        if compiled is not None
        else (None, None)
    )
    return StrictDefinitionRevision(
        definition_id=definition_id,
        revision=revision,
        source_yaml=source_yaml,
        source_sha256=source_sha256,
        canonical_sha256=canonical_sha256,
        max_live_codex_jobs=max_live_codex_jobs,
        created_at="2026-12-03T00:00:00Z",
        etag='"isolated-test-revision"',
        definition=definition,
        contract=compiled,
        contract_json_canonical=(compiled.contract_json_canonical if compiled else None),
        contract_sha256=contract_sha256,
        binding_digest=binding_digest,
    )


def _child_task(
    name: str,
    definition_id: str,
    *,
    revision: int = 1,
    input_value: object | None = None,
) -> dict[str, Any]:
    return {
        name: {
            "call": "codexbridge-workflow",
            "with": {
                "definition_id": definition_id,
                "revision": revision,
                "input": {} if input_value is None else input_value,
            },
        }
    }


def _agent_task() -> dict[str, Any]:
    return {
        "agent": {
            "call": "codexbridge-agent",
            "with": {
                "provider": "codex",
                "target": "default",
                "session": {"mode": "new"},
                "prompt": "Return a short result",
                "bindings": {},
                "response": {
                    "format": "json",
                    "schema": {"type": "object", "additionalProperties": False},
                },
                "wait": False,
            },
        }
    }


def _resolver(revisions: dict[tuple[str, int], StrictDefinitionRevision]):
    calls: Counter[tuple[str, int]] = Counter()

    def resolve(definition_id: str, revision: int) -> StrictDefinitionRevision:
        key = (definition_id, revision)
        calls[key] += 1
        try:
            return revisions[key]
        except KeyError as error:
            raise LookupError(key) from error

    return resolve, calls


def _compile(
    root: StrictDefinitionRevision, revisions: dict[tuple[str, int], StrictDefinitionRevision]
):
    from codex_bridge.workflows.child_workflow_graph import validate_d6_definition

    resolve, calls = _resolver(revisions)
    return validate_d6_definition(root, resolve), calls


def test_private_validator_builds_escaped_edges_and_keeps_public_validator_closed() -> None:
    root_definition = _definition(
        [
            _child_task(
                "a~/b",
                ALPHA_ID,
                input_value={"item": "${ .item }", "nested": {"nil": None, "count": 2}},
            ),
            {
                "iterate": {
                    "for": {"in": "${ .items }", "each": "item", "at": "index"},
                    "do": [_child_task("loop/call", ALPHA_ID, input_value={"item": "${ $item }"})],
                }
            },
            _child_task("mapped", ALPHA_ID, input_value="${ {item: .item} }"),
        ],
        name="root",
    )
    root = _revision(ROOT_ID, root_definition)
    alpha = _revision(ALPHA_ID, _definition([{"done": {"set": {"ok": True}}}], name="alpha"))

    plan, calls = _compile(root, {(ALPHA_ID, 1): alpha})

    assert [edge.node_pointer for edge in plan.edges] == [
        "/do/0/a~0~1b",
        "/do/1/iterate/do/0/loop~1call",
        "/do/2/mapped",
    ]
    assert len(plan.nodes) == 2
    assert calls == Counter({(ALPHA_ID, 1): 1})
    assert plan.requires_agent is False
    with pytest.raises(OwsError):
        validate_workflow(root.definition, strict_contract=root.contract)


def test_private_validator_accepts_d5_loop_call_without_opening_public_validator() -> None:
    root = _revision(
        ROOT_ID,
        _definition(
            [
                {
                    "each-item": {
                        "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                        "for": {
                            "in": '${ ["one"] }',
                            "each": "item",
                            "at": "index",
                        },
                        "do": [
                            _child_task(
                                "child",
                                ALPHA_ID,
                                input_value={"item": "${ $item }"},
                            )
                        ],
                    }
                }
            ],
            name="d5-parent",
        ),
    )
    child = _revision(
        ALPHA_ID,
        _definition([{"done": {"set": {"ok": True}}}], name="child"),
    )

    plan, _calls = _compile(root, {(ALPHA_ID, 1): child})

    assert [edge.node_pointer for edge in plan.edges] == ["/do/0/each-item/do/0/child"]
    assert plan.requires_agent is False
    with pytest.raises(OwsError):
        validate_workflow(root.definition, strict_contract=root.contract)


def test_private_validator_accepts_d5_agent_and_child_call_in_same_revision() -> None:
    root = _revision(
        ROOT_ID,
        _definition(
            [
                {
                    "each-item": {
                        "metadata": {"codexbridge-loop": {"version": 1, "mode": "for"}},
                        "for": {"in": '${ ["one"] }', "each": "item", "at": "index"},
                        "do": [
                            _agent_task(),
                            _child_task("child", ALPHA_ID, input_value={}),
                        ],
                    }
                }
            ],
            name="d5-agent-child-caller",
        ),
    )
    child = _revision(
        ALPHA_ID,
        _definition([{"done": {"set": {"ok": True}}}], name="child"),
    )

    plan, _calls = _compile(root, {(ALPHA_ID, 1): child})

    assert plan.requires_agent is True
    assert len(plan.edges) == 1
    with pytest.raises(OwsError):
        validate_workflow(root.definition, strict_contract=root.contract)


def test_static_dag_resolves_shared_revision_once_and_serializes_deterministically() -> None:
    root = _revision(
        ROOT_ID,
        _definition([_child_task("alpha", ALPHA_ID), _child_task("beta", BETA_ID)], name="root"),
    )
    alpha = _revision(ALPHA_ID, _definition([_child_task("gamma_a", GAMMA_ID)], name="alpha"))
    beta = _revision(BETA_ID, _definition([_child_task("gamma_b", GAMMA_ID)], name="beta"))
    gamma = _revision(GAMMA_ID, _definition([{"done": {"set": {"ok": True}}}], name="gamma"))
    revisions = {
        (key, 1): value for key, value in ((ALPHA_ID, alpha), (BETA_ID, beta), (GAMMA_ID, gamma))
    }

    first, calls = _compile(root, revisions)
    second, _ = _compile(root, revisions)

    assert [(node.definition_id, node.revision) for node in first.nodes] == sorted(
        [(ROOT_ID, 1), (ALPHA_ID, 1), (BETA_ID, 1), (GAMMA_ID, 1)]
    )
    assert len(first.edges) == 4
    assert calls == Counter({(ALPHA_ID, 1): 1, (BETA_ID, 1): 1, (GAMMA_ID, 1): 1})
    assert first.graph_sha256 == second.graph_sha256
    assert first.canonical_json == second.canonical_json
    assert first.graph_sha256 == sha256_json(
        {"domain": "codexbridge-child-workflow-graph-v1", "graph": json.loads(first.canonical_json)}
    )
    assert "prompt" not in first.canonical_json
    assert "${" not in first.canonical_json


def test_call_like_strings_outside_the_task_tree_do_not_create_edges() -> None:
    from codex_bridge.workflows.child_workflow_graph import validate_d6_definition

    root = _revision(
        ROOT_ID,
        _definition(
            [
                {
                    "literal": {
                        "set": {
                            "prompt": "codexbridge-workflow",
                            "schema": {"call": "codexbridge-workflow"},
                            "data": {"call": "codexbridge-workflow", "with": {}},
                        }
                    }
                }
            ],
            name="no-edge",
        ),
    )

    def fail_if_called(_definition_id: str, _revision: int) -> StrictDefinitionRevision:
        pytest.fail("unexpected child resolution")

    plan = validate_d6_definition(root, fail_if_called)

    assert len(plan.nodes) == 1
    assert plan.edges == ()


def test_agent_capability_propagates_from_verified_leaf_and_checks_root_sentinel() -> None:
    root = _revision(ROOT_ID, _definition([_child_task("agent_leaf", ALPHA_ID)], name="root"))
    agent = {
        "review": {
            "call": "codexbridge-agent",
            "with": {
                "provider": "codex",
                "target": "default",
                "session": {"mode": "new"},
                "prompt": "Review {{source}}",
                "bindings": {"source": {"from": "${ .source }", "format": "text"}},
                "response": {
                    "format": "json",
                    "schema": {
                        "type": "object",
                        "properties": {"result": {"type": "string"}},
                        "required": ["result"],
                        "additionalProperties": False,
                    },
                },
                "wait": False,
            },
        }
    }
    leaf = _revision(ALPHA_ID, _definition([agent], name="agent"))

    plan, _ = _compile(root, {(ALPHA_ID, 1): leaf})

    assert plan.requires_agent is True
    assert (
        next(node for node in plan.nodes if node.definition_id == ALPHA_ID).local_capability
        == "strict_agent"
    )


@pytest.mark.parametrize(
    "wire",
    [
        {"definition_id": ALPHA_ID, "revision": True, "input": {}},
        {"definition_id": ALPHA_ID, "revision": 0, "input": {}},
        {"definition_id": ALPHA_ID, "revision": "latest", "input": {}},
        {"definition_id": ALPHA_ID.upper(), "revision": 1, "input": {}},
        {"definition_id": ALPHA_ID, "revision": 1},
        {"definition_id": ALPHA_ID, "revision": 1, "input": {}, "workspace": "other"},
        {"definition_id": ALPHA_ID, "revision": 1, "input": None},
        {"definition_id": ALPHA_ID, "revision": 1, "input": []},
        {"definition_id": ALPHA_ID, "revision": 1, "input": "literal"},
        {"definition_id": "${ .definition_id }", "revision": 1, "input": {}},
        {"definition_id": ALPHA_ID, "revision": 1, "input": {"x": "${ $missing }"}},
        {"definition_id": ALPHA_ID, "revision": 1, "input": "${ .x"},
    ],
)
def test_invalid_call_wire_or_jq_is_rejected(wire: dict[str, Any]) -> None:
    root = _revision(
        ROOT_ID,
        _definition([{"child": {"call": "codexbridge-workflow", "with": wire}}], name="root"),
    )
    alpha = _revision(ALPHA_ID, _definition([{"done": {"set": {"ok": True}}}], name="alpha"))

    with pytest.raises(ValueError):
        _compile(root, {(ALPHA_ID, 1): alpha})


def test_cycles_missing_mismatched_and_legacy_revisions_are_rejected() -> None:
    root = _revision(ROOT_ID, _definition([_child_task("alpha", ALPHA_ID)], name="root"))
    alpha_cycle = _revision(ALPHA_ID, _definition([_child_task("root", ROOT_ID)], name="alpha"))
    with pytest.raises(ValueError):
        _compile(root, {(ALPHA_ID, 1): alpha_cycle})

    self_cycle = _revision(ROOT_ID, _definition([_child_task("self", ROOT_ID)], name="self"))
    with pytest.raises(ValueError, match="cycle"):
        _compile(self_cycle, {})

    missing_resolver, _ = _resolver({})
    from codex_bridge.workflows.child_workflow_graph import validate_d6_definition

    with pytest.raises(ValueError):
        validate_d6_definition(root, missing_resolver)

    wrong_identity = _revision(
        BETA_ID, _definition([{"done": {"set": {"ok": True}}}], name="wrong")
    )
    with pytest.raises(ValueError):
        validate_d6_definition(root, lambda _definition_id, _revision: wrong_identity)

    legacy = _revision(
        ALPHA_ID, _definition([{"done": {"set": {"ok": True}}}], name="legacy"), strict=False
    )
    with pytest.raises(ValueError):
        _compile(root, {(ALPHA_ID, 1): legacy})


def test_d5_caller_is_valid_only_in_private_graph_path_and_checks_loop_scope() -> None:
    from codex_bridge.workflows.child_workflow_graph import validate_d6_definition

    d5_tasks = [
        {
            "watch": {
                "metadata": {
                    "codexbridge-loop": {
                        "version": 1,
                        "mode": "while",
                        "condition": "${ true }",
                        "max_iterations": 2,
                    }
                },
                "do": [{"tick": {"set": {"seen": True}}}],
            }
        }
    ]
    leaf = _revision(ALPHA_ID, _definition(d5_tasks, name="d5-leaf"))
    child_free, _ = _compile(leaf, {})
    assert len(child_free.nodes) == 1

    d5_contract = _contract()
    d5_contract["variables"] = [
        {
            "declaration_id": "loop-count",
            "name": "loop-count",
            "owner_scope": "/do/0/watch",
            "value_schema": {"type": "integer"},
            "sensitivity": "public",
            "initial": 0,
        }
    ]
    d5_caller = _revision(
        ROOT_ID,
        _definition(
            [
                {
                    "watch": {
                        "metadata": {
                            "codexbridge-loop": {
                                "version": 1,
                                "mode": "while",
                                "condition": "${ true }",
                                "max_iterations": 2,
                            }
                        },
                        "do": [
                            _child_task(
                                "child",
                                ALPHA_ID,
                                input_value={
                                    "item": (
                                        '${ if $cbvars.scopes["/do/0/watch"]'
                                        '["loop-count"] == 1 then $index else $index end }'
                                    )
                                },
                            )
                        ],
                    }
                }
            ],
            name="d5-caller",
        ),
        contract_raw=d5_contract,
    )
    valid_plan, _ = _compile(d5_caller, {(ALPHA_ID, 1): leaf})
    assert [edge.node_pointer for edge in valid_plan.edges] == ["/do/0/watch/do/0/child"]
    with pytest.raises(OwsError, match="unsupported call target 'codexbridge-workflow'"):
        validate_workflow(d5_caller.definition, strict_contract=d5_caller.contract)

    invalid_scope_definition = {
        **d5_caller.definition,
        "do": [
            {
                "watch": {
                    **d5_caller.definition["do"][0]["watch"],
                    "do": [
                        _child_task(
                            "child",
                            ALPHA_ID,
                            input_value={
                                "item": ('${ $cbvars.scopes["/do/0/not-a-loop"]["loop-count"] }')
                            },
                        )
                    ],
                }
            }
        ],
    }
    invalid_scope_caller = _revision(
        ROOT_ID,
        invalid_scope_definition,
        contract_raw=d5_contract,
    )
    with pytest.raises(ValueError):
        validate_d6_definition(invalid_scope_caller, lambda _definition_id, _revision: leaf)

    d5_agent_leaf = _revision(
        ALPHA_ID,
        _definition(
            [
                *d5_tasks,
                _agent_task(),
            ],
            name="d5-agent-leaf",
        ),
    )
    agent_plan, _ = _compile(d5_agent_leaf, {})
    assert agent_plan.requires_agent is True


def test_legacy_job_leaf_and_agent_without_sentinel_are_rejected() -> None:
    root = _revision(ROOT_ID, _definition([_child_task("job", ALPHA_ID)], name="root"))
    job = _revision(
        ALPHA_ID,
        _definition(
            [
                {
                    "job": {
                        "call": "mock-job",
                        "with": {"operation": "process", "payload": {}, "duration_ms": 0},
                    }
                }
            ],
            name="job",
        ),
    )
    with pytest.raises(ValueError):
        _compile(root, {(ALPHA_ID, 1): job})

    agent = _revision(
        ALPHA_ID,
        _definition(
            [
                {
                    "agent": {
                        "call": "codexbridge-agent",
                        "with": {
                            "provider": "codex",
                            "target": "default",
                            "session": {"mode": "new"},
                            "prompt": "Run",
                            "bindings": {},
                            "response": {"format": "json", "schema": {"type": "object"}},
                            "wait": False,
                        },
                    }
                }
            ],
            name="agent",
        ),
        max_live_codex_jobs=2,
    )
    with pytest.raises(ValueError):
        _compile(root, {(ALPHA_ID, 1): agent})


def test_verified_content_hashes_and_graph_revision_inputs_affect_digest() -> None:
    base_definition = _definition([_child_task("child", ALPHA_ID)], name="root")
    base_root = _revision(ROOT_ID, base_definition)
    alpha_v1 = _revision(ALPHA_ID, _definition([{"done": {"set": {"ok": True}}}], name="alpha"))
    base, _ = _compile(base_root, {(ALPHA_ID, 1): alpha_v1})

    changed_input_definition = _definition(
        [_child_task("child", ALPHA_ID, input_value={"value": 1})],
        name="root",
    )
    changed_input, _ = _compile(
        _revision(ROOT_ID, changed_input_definition),
        {(ALPHA_ID, 1): alpha_v1},
    )
    changed_edge_definition = _definition([_child_task("renamed", ALPHA_ID)], name="root")
    changed_edge, _ = _compile(
        _revision(ROOT_ID, changed_edge_definition),
        {(ALPHA_ID, 1): alpha_v1},
    )
    changed_contract_raw = _contract()
    changed_contract_raw["input_schema"] = {
        **changed_contract_raw["input_schema"],
        "properties": {"value": {"type": "integer"}},
    }
    changed_contract, _ = _compile(
        _revision(ROOT_ID, base_definition, contract_raw=changed_contract_raw),
        {(ALPHA_ID, 1): alpha_v1},
    )
    alpha_v2 = _revision(
        ALPHA_ID,
        _definition([{"done": {"set": {"ok": True}}}], name="alpha-v2"),
        revision=2,
    )
    revision_2_root = _revision(
        ROOT_ID,
        _definition([_child_task("child", ALPHA_ID, revision=2)], name="root"),
    )
    changed_revision, _ = _compile(revision_2_root, {(ALPHA_ID, 2): alpha_v2})

    assert (
        len(
            {
                base.graph_sha256,
                changed_input.graph_sha256,
                changed_edge.graph_sha256,
                changed_contract.graph_sha256,
            }
        )
        == 4
    )
    assert changed_revision.graph_sha256 != base.graph_sha256

    tampered_source_hash = replace(base_root, source_sha256="f" * 64)
    tampered_contract_hash = replace(base_root, contract_sha256="f" * 64)
    tampered_binding = replace(base_root, binding_digest="f" * 64)
    tampered_definition = dict(base_definition)
    tampered_definition["document"] = {**base_definition["document"], "name": "changed"}
    tampered_body = replace(base_root, definition=tampered_definition)
    with pytest.raises(ValueError):
        _compile(tampered_source_hash, {(ALPHA_ID, 1): alpha_v1})
    with pytest.raises(ValueError):
        _compile(tampered_contract_hash, {(ALPHA_ID, 1): alpha_v1})
    with pytest.raises(ValueError):
        _compile(tampered_binding, {(ALPHA_ID, 1): alpha_v1})
    with pytest.raises(ValueError):
        _compile(tampered_body, {(ALPHA_ID, 1): alpha_v1})


def test_default_definition_save_path_keeps_rejecting_child_wire(tmp_path) -> None:
    from codex_bridge.workflows.child_workflow_graph import validate_d6_definition

    root_definition = _definition([_child_task("child", ALPHA_ID)], name="root")
    store = StrictWorkflowDefinitionStore(tmp_path / "state")
    store.initialize_new_database()
    saved_leaf = store.create(
        mutation_request_id="d6-i1a-child-free-strict-create-0001",
        source_yaml=yaml.safe_dump(
            _definition([{"done": {"set": {"ok": True}}}], name="stored-leaf"),
            sort_keys=False,
            allow_unicode=True,
        ),
        max_live_codex_jobs=1,
        contract=_contract(),
    )
    verified_leaf = store.get(saved_leaf.definition_id, 1)

    def fail_if_called(_definition_id: str, _revision: int) -> StrictDefinitionRevision:
        pytest.fail("unexpected child resolution")

    plan = validate_d6_definition(verified_leaf, fail_if_called)
    assert plan.nodes[0].definition_id == verified_leaf.definition_id

    with pytest.raises(DefinitionInvalid):
        store.create(
            mutation_request_id="d6-i1a-child-wire-rejected-0001",
            source_yaml=yaml.safe_dump(root_definition, sort_keys=False, allow_unicode=True),
            max_live_codex_jobs=1,
            contract=_contract(),
        )


def test_static_revision_cache_reuses_preparation_and_keeps_identity_and_resolver_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import child_workflow_graph as graph

    graph._prepare_revision_static_cached.cache_clear()
    root = _revision(ROOT_ID, _definition([_child_task("child", ALPHA_ID)], name="root"))
    child = _revision(ALPHA_ID, _definition([{"done": {"set": {"ok": True}}}], name="leaf"))
    resolver_calls: Counter[tuple[str, int]] = Counter()
    identity_calls = 0
    original_identity = graph._validate_revision_identity

    def resolve(definition_id: str, revision: int) -> StrictDefinitionRevision:
        resolver_calls[(definition_id, revision)] += 1
        return child

    def observe_identity(
        revision: StrictDefinitionRevision,
        key: Any,
    ) -> dict[str, Any]:
        nonlocal identity_calls
        identity_calls += 1
        return original_identity(revision, key)

    schema_reads = 0
    original_schema_validation = graph.validate_official_schema

    def observe_schema_validation(
        definition: Any,
        schema_path: Any = None,
    ) -> None:
        nonlocal schema_reads
        schema_reads += 1
        original_schema_validation(definition, schema_path)

    monkeypatch.setattr(graph, "_validate_revision_identity", observe_identity)
    try:
        first = graph.validate_d6_definition(root, resolve)
        monkeypatch.setattr(graph, "validate_official_schema", observe_schema_validation)
        second = graph.validate_d6_definition(root, resolve)

        assert first.graph_sha256 == second.graph_sha256
        assert first.canonical_json == second.canonical_json
        assert resolver_calls == Counter({(ALPHA_ID, 1): 2})
        assert identity_calls == 4
        assert schema_reads == 2
        info = graph._prepare_revision_static_cached.cache_info()
        assert (info.hits, info.misses, info.currsize) == (2, 2, 2)

        cached = graph._prepare_revision_static_cached(
            canonical_json(root.definition),
            root.contract_json_canonical,
            root.max_live_codex_jobs,
            graph._D6_STATIC_PREPARATION_MODE,
        )
        assert cached.kind.value == "strict_pure"
        assert cached.has_agent_calls is False
        assert len(cached.calls) == 1
        assert cached.calls[0].node_pointer == "/do/0/child"
        assert cached.calls[0].callee == graph.WorkflowRevisionKey(ALPHA_ID, 1)
        assert not hasattr(cached.calls[0], "call")
        assert not hasattr(cached, "definition")
        assert not hasattr(cached, "contract")
        with pytest.raises((AttributeError, TypeError)):
            cached.calls = ()
        with pytest.raises((AttributeError, TypeError)):
            cached.calls[0].node_pointer = "/tampered"
    finally:
        graph._prepare_revision_static_cached.cache_clear()


def test_static_revision_cache_key_separates_child_contract_and_job_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import child_workflow_graph as graph

    graph._prepare_revision_static_cached.cache_clear()
    try:
        child_free = _definition([{"done": {"set": {"ok": True}}}], name="same")
        revision_one = _revision(ALPHA_ID, child_free, revision=1)
        revision_two = _revision(BETA_ID, child_free, revision=2)
        graph.validate_d6_definition(revision_one, lambda *_args: pytest.fail("unexpected child"))
        graph.validate_d6_definition(revision_two, lambda *_args: pytest.fail("unexpected child"))
        assert graph._prepare_revision_static_cached.cache_info().hits == 1

        original_prepare = graph._prepare_revision_static

        def prepared_static(
            _definition: dict[str, Any],
            _contract: Any,
            _max_live_codex_jobs: int,
        ) -> Any:
            return graph._StaticRevisionPreparation(
                graph.StrictTaskTreeKind.STRICT_PURE,
                False,
                False,
                (),
            )

        monkeypatch.setattr(graph, "_prepare_revision_static", prepared_static)
        definition_json = canonical_json(child_free)
        contract_json = compile_contract(_contract()).contract_json_canonical
        graph._prepare_revision_static_cached(
            definition_json,
            contract_json,
            2,
            graph._D6_STATIC_PREPARATION_MODE,
        )
        different_contract = _contract()
        different_contract["input_schema"] = {
            **different_contract["input_schema"],
            "properties": {"value": {"type": "integer"}},
        }
        graph._prepare_revision_static_cached(
            definition_json,
            compile_contract(different_contract).contract_json_canonical,
            1,
            graph._D6_STATIC_PREPARATION_MODE,
        )

        root_alpha_json = canonical_json(_definition([_child_task("child", ALPHA_ID)], name="root"))
        root_beta_json = canonical_json(_definition([_child_task("child", BETA_ID)], name="root"))
        misses_before_children = graph._prepare_revision_static_cached.cache_info().misses
        graph._prepare_revision_static_cached(
            root_alpha_json,
            contract_json,
            1,
            graph._D6_STATIC_PREPARATION_MODE,
        )
        graph._prepare_revision_static_cached(
            root_beta_json,
            contract_json,
            1,
            graph._D6_STATIC_PREPARATION_MODE,
        )
        assert (
            graph._prepare_revision_static_cached.cache_info().misses == misses_before_children + 2
        )
        monkeypatch.setattr(graph, "_prepare_revision_static", original_prepare)
    finally:
        graph._prepare_revision_static_cached.cache_clear()


@pytest.mark.parametrize("tamper", ["source", "definition", "contract"])
def test_static_revision_cache_does_not_bypass_warm_revision_identity(tamper: str) -> None:
    from codex_bridge.workflows import child_workflow_graph as graph

    graph._prepare_revision_static_cached.cache_clear()
    root = _revision(ROOT_ID, _definition([_child_task("child", ALPHA_ID)], name="root"))
    child = _revision(ALPHA_ID, _definition([{"done": {"set": {"ok": True}}}], name="leaf"))
    try:
        graph.validate_d6_definition(root, lambda *_args: child)
        warmed = graph._prepare_revision_static_cached.cache_info()

        if tamper == "source":
            changed = replace(child, source_yaml=child.source_yaml + "\n# changed")
        elif tamper == "definition":
            changed_definition = _definition([{"done": {"set": {"changed": True}}}], name="leaf")
            changed = replace(child, definition=changed_definition)
        else:
            changed_contract = _contract()
            changed_contract["input_schema"] = {
                **changed_contract["input_schema"],
                "properties": {"value": {"type": "integer"}},
            }
            changed = replace(child, contract=compile_contract(changed_contract))

        with pytest.raises(ValueError):
            graph.validate_d6_definition(root, lambda *_args: changed)
        after = graph._prepare_revision_static_cached.cache_info()
        assert after.misses == warmed.misses
        assert after.currsize == warmed.currsize
        assert after.hits == warmed.hits + 1
    finally:
        graph._prepare_revision_static_cached.cache_clear()


def test_static_revision_cache_stores_only_successes_and_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import child_workflow_graph as graph

    cache = graph._prepare_revision_static_cached
    cache.cache_clear()
    invalid = _revision(ROOT_ID, _definition([{"broken": []}], name="invalid"))
    for _ in range(2):
        with pytest.raises(ValueError):
            graph.validate_d6_definition(invalid, lambda *_args: pytest.fail("unexpected child"))
    failed_info = cache.cache_info()
    assert failed_info.currsize == 0
    assert failed_info.misses == 2

    cache.cache_clear()
    contract_json = compile_contract(_contract()).contract_json_canonical
    monkeypatch.setattr(
        graph,
        "_prepare_revision_static",
        lambda *_args: graph._StaticRevisionPreparation(
            graph.StrictTaskTreeKind.STRICT_PURE,
            False,
            False,
            (),
        ),
    )
    try:
        for index in range(129):
            definition = _definition([{"done": {"set": {"index": index}}}], name=f"item-{index}")
            cache(
                canonical_json(definition),
                contract_json,
                1,
                graph._D6_STATIC_PREPARATION_MODE,
            )
        info = cache.cache_info()
        assert info.maxsize == 128
        assert info.currsize == 128
        assert info.misses == 129
    finally:
        cache.cache_clear()


def test_static_revision_cache_bypasses_external_jq_module_expressions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import child_workflow_graph as graph

    cache = graph._prepare_revision_static_cached
    cache.cache_clear()
    definition = _definition(
        [{"compute": {"set": {"value": '${import "custom" as custom; custom::value}'}}}],
        name="external-module",
    )
    revision = _revision(ROOT_ID, definition)
    prepared_calls = 0

    def prepare_without_external_io(
        _definition: dict[str, Any],
        _contract: Any,
        _max_live_codex_jobs: int,
    ) -> Any:
        nonlocal prepared_calls
        prepared_calls += 1
        return graph._StaticRevisionPreparation(
            graph.StrictTaskTreeKind.STRICT_PURE,
            False,
            False,
            (),
        )

    monkeypatch.setattr(graph, "_prepare_revision_static", prepare_without_external_io)
    try:
        for _ in range(2):
            graph.validate_d6_definition(revision, lambda *_args: pytest.fail("unexpected child"))
        assert prepared_calls == 2
        assert (
            cache.cache_info().hits,
            cache.cache_info().misses,
            cache.cache_info().currsize,
        ) == (
            0,
            0,
            0,
        )
    finally:
        cache.cache_clear()
