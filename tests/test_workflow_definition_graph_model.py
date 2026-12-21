from __future__ import annotations

from pathlib import Path

import pytest

from codex_bridge.console.workflow_definition_graph_model import (
    apply_node_property_fragment,
    parse_workflow_definition_graph,
)

_ROOT = Path(__file__).resolve().parents[1]


def test_projects_d7_recipe_with_stable_pointers_scopes_branches_and_loop_badges() -> None:
    source = (
        _ROOT / "docs/workflow-design/phases/d7-i1-multi-issue-pure-recipe/root.yaml"
    ).read_text(encoding="utf-8")

    graph = parse_workflow_definition_graph(source)

    assert graph.error is None
    assert graph.nodes[0].pointer == "/do/0/initialize-input-snapshot"
    loop = next(node for node in graph.nodes if node.name == "process-issues")
    assert loop.pointer == "/do/10/process-issues"
    assert loop.loop_mode == "for"
    assert loop.child_scope == f"{loop.pointer}/do"
    assert any(scope.pointer == loop.child_scope for scope in graph.scopes)
    assert any(edge.kind == "branch" for edge in graph.edges)
    assert any(
        edge.kind == "scope_exit" and edge.target == "@scope:/do:exit" for edge in graph.edges
    )
    assert len(graph.nodes) < 256
    assert len(graph.edges) < 1024


@pytest.mark.parametrize(
    "relative_path",
    [
        "poc/ows/fixtures/workflow.yaml",
        "docs/workflow-design/phases/d6-i6-acceptance-recipe/pure/root.yaml",
        "docs/workflow-design/phases/d6-i6-acceptance-recipe/agent/root.yaml",
        "docs/workflow-design/phases/d5-i5-repair-loop-recipe/definition.yaml",
    ],
)
def test_projects_existing_legacy_d6_and_structured_loop_sources(relative_path: str) -> None:
    source = (_ROOT / relative_path).read_text(encoding="utf-8")

    graph = parse_workflow_definition_graph(source)

    assert graph.error is None
    assert graph.nodes
    assert len({node.pointer for node in graph.nodes}) == len(graph.nodes)
    assert all(node.pointer.startswith("/do/") for node in graph.nodes)
    if "d5-i5-repair-loop-recipe" in relative_path:
        assert {node.loop_mode for node in graph.nodes} >= {"for", "repeat-until"}


def test_projects_the_existing_d5_structured_while_metadata_shape() -> None:
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: while, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - watch:
      metadata:
        display_name: "監視条件 🌙"
        codexbridge-loop:
          version: 1
          mode: while
          condition: ${ true }
          max_iterations: 2
      do:
        - tick: {set: {value: 1}}
"""

    graph = parse_workflow_definition_graph(source)

    loop = graph.node("/do/0/watch")
    assert graph.error is None
    assert loop.operation == "do"
    assert loop.loop_mode == "while"
    assert loop.display_name == "監視条件 🌙"
    assert loop.child_scope == "/do/0/watch/do"
    properties = {prop.path: prop for prop in loop.properties}
    assert properties[("metadata", "codexbridge-loop", "condition")].editable
    assert properties[("metadata", "codexbridge-loop", "max_iterations")].editable
    assert ("metadata", "codexbridge-loop", "at") not in properties

    edited = apply_node_property_fragment(
        graph,
        loop.pointer,
        ("metadata", "codexbridge-loop", "condition"),
        "${ false }",
        current_source=source,
    )
    assert edited.error is None
    assert edited.source == source.replace("condition: ${ true }", "condition: ${ false }")


def test_display_name_is_independent_of_internal_name_and_blank_is_available_for_fallback() -> None:
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: display-name, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - internal_task:
      metadata: {display_name: "長い日本語の表示名を省略しても内部名は保持"}
      set: {value: 1}
  - empty_alias:
      metadata: {display_name: "   "}
      set: {value: 2}
"""

    graph = parse_workflow_definition_graph(source)

    assert graph.error is None
    first = graph.node("/do/0/internal_task")
    second = graph.node("/do/1/empty_alias")
    assert first.name == "internal_task"
    assert first.display_name == "長い日本語の表示名を省略しても内部名は保持"
    assert second.name == "empty_alias"
    assert second.display_name == "   "


def test_repeat_until_graph_has_no_zero_iteration_exit_edge() -> None:
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: repeat, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - repeat:
      metadata:
        codexbridge-loop:
          version: 1
          mode: repeat-until
          condition: "${ .done }"
          max_iterations: 3
      do:
        - body: {set: "${ 1 }"}
"""

    graph = parse_workflow_definition_graph(source)

    assert graph.error is None
    loop = graph.node("/do/0/repeat")
    assert loop.child_scope == "/do/0/repeat/do"
    assert not any(
        edge.source == loop.pointer and edge.kind == "loop_exit" and edge.label == "zero iterations"
        for edge in graph.edges
    )
    assert any(edge.source == loop.pointer and edge.kind == "loop_body" for edge in graph.edges)


def test_task_pointer_uses_the_existing_json_pointer_escape_rules() -> None:
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: pointer, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - a/b~c: {set: {value: ready}}
"""

    graph = parse_workflow_definition_graph(source)

    assert graph.node("/do/0/a~1b~0c").name == "a/b~c"


def test_property_editor_rejects_non_json_flow_duplicate_and_tag_fragments() -> None:
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: sample, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - update: {set: {value: old}}
"""
    graph = parse_workflow_definition_graph(source)

    results = [
        apply_node_property_fragment(
            graph,
            "/do/0/update",
            ("set", "value"),
            fragment,
            current_source=source,
        )
        for fragment in ("{value: 1}", '{"value": 1, "value": 2}', "!!str altered")
    ]

    assert all(result.source is None for result in results)
    assert all(result.error == "unsupported_fragment" for result in results)


def test_property_patch_preserves_every_byte_outside_value_and_unknown_sibling() -> None:
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: sample, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - update:
      call: codexbridge-variable
      with:
        value: [1, 2] # keep this comment
        future_option: 'keep quoted'
  - done: {set: '${ . }'}
"""
    graph = parse_workflow_definition_graph(source)
    prop = next(
        item for item in graph.node("/do/0/update").properties if item.path == ("with", "value")
    )
    assert prop.editable

    result = apply_node_property_fragment(
        graph,
        "/do/0/update",
        ("with", "value"),
        "[3, 4]",
        current_source=source,
    )

    expected = source.replace("value: [1, 2]", "value: [3, 4]")
    assert result.error is None
    assert result.source == expected
    assert "future_option: 'keep quoted'" in result.source
    assert "# keep this comment" in result.source


def test_scalar_property_patch_rejects_stale_source_and_preserves_original() -> None:
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: sample, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - update: {set: {value: old, extra: keep}}
"""
    graph = parse_workflow_definition_graph(source)

    stale = apply_node_property_fragment(
        graph,
        "/do/0/update",
        ("set", "value"),
        "new",
        current_source=source + "# newer draft\n",
    )
    applied = apply_node_property_fragment(
        graph,
        "/do/0/update",
        ("set", "value"),
        "new",
        current_source=source,
    )

    assert stale.source is None
    assert stale.error == "stale_source"
    assert applied.error is None
    assert applied.source == source.replace("value: old", "value: new")


@pytest.mark.parametrize(
    "source",
    [
        """document: &doc {dsl: 1.0.3, namespace: codexbridge, name: sample, version: 1.0.0}
evaluate: *doc
do: []
""",
        """document: {dsl: 1.0.3, dsl: 1.0.3}
evaluate: {language: jq, mode: strict}
do: []
""",
        """document: {dsl: 1.0.3, namespace: codexbridge, name: sample, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - update:
      set: >-
        expression
""",
    ],
)
def test_unsupported_yaml_is_visible_as_fallback_and_never_rewritten(source: str) -> None:
    graph = parse_workflow_definition_graph(source)

    assert graph.error is not None or any(
        not prop.editable for node in graph.nodes for prop in node.properties
    )
    assert graph.source_yaml == source


def test_malformed_yaml_and_oversize_source_fail_gracefully() -> None:
    malformed = parse_workflow_definition_graph("do: [not valid")
    oversized = parse_workflow_definition_graph("x" * (64 * 1024 + 1))

    assert malformed.error == "invalid_yaml"
    assert oversized.error == "source_too_large"
    assert malformed.nodes == ()
    assert oversized.nodes == ()


def test_empty_new_draft_has_its_own_graph_fallback_reason() -> None:
    graph = parse_workflow_definition_graph("")

    assert graph.error == "empty_source"
