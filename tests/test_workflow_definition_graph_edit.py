from __future__ import annotations

import importlib

import pytest

from codex_bridge.console.workflow_definition_graph_model import parse_workflow_definition_graph


@pytest.fixture
def edit_api():
    try:
        return importlib.import_module("codex_bridge.console.workflow_definition_graph_edit")
    except ModuleNotFoundError:
        return None


def _graph(source: str):
    graph = parse_workflow_definition_graph(source)
    assert graph.error is None
    return graph


def test_add_task_uses_exact_nested_ast_scope_and_keeps_other_source(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - group:
      do:
        - first: {set: "${ 1 }"} # keep task comment
        - second:
            set: "${ 2 }"
  - malformed: scalar
"""
    graph = _graph(source)
    fragment = edit_api.build_task_fragment("new-task", "set")

    result = edit_api.add_graph_task(
        graph,
        "/do/0/group/do",
        fragment,
        after_node_pointer="/do/0/group/do/0/first",
        current_source=source,
    )

    assert result.error is None
    assert result.selected_pointer == "/do/0/group/do/1/new-task"
    assert result.source is not None
    assert "# keep task comment" in result.source
    assert "  - malformed: scalar\n" in result.source
    assert (
        result.source.index("first:")
        < result.source.index("new-task:")
        < result.source.index("second:")
    )


def test_move_swaps_exact_task_blocks_and_preserves_comments_and_unknown_fields(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - first:
      custom: "keep first"
      set: "${ 1 }" # first comment

  - second: {set: "${ 2 }", future: true} # second comment
"""
    result = edit_api.move_graph_task(_graph(source), "/do/1/second", "up", current_source=source)

    assert result.error is None
    assert result.selected_pointer == "/do/0/second"
    assert result.source is not None
    assert result.source.index("second:") < result.source.index("first:")
    assert "# first comment" in result.source
    assert "# second comment" in result.source
    assert "future: true" in result.source
    assert 'custom: "keep first"' in result.source


def test_rename_updates_only_explicit_same_scope_targets(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - old:
      set: "${ 1 }"
  - route:
      then: old
  - branch:
      switch:
        - ready:
            when: "${ true }"
            then: old
  - nested:
      do:
        - old:
            set: "${ 2 }"
        - nested-route:
            then: old
"""
    result = edit_api.rename_graph_task(
        _graph(source), "/do/0/old", "renamed", current_source=source
    )

    assert result.error is None
    assert result.selected_pointer == "/do/0/renamed"
    assert result.source is not None
    assert '- "renamed":' in result.source
    assert 'then: "renamed"' in result.source
    assert "- old:" in result.source
    assert "then: old" in result.source
    assert "${ true }" in result.source


def test_display_name_edit_roundtrips_unicode_and_preserves_loop_metadata(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: alias-edit, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - watch:
      metadata:
        codexbridge-loop: {version: 1, mode: while, condition: '${ true }'}
        vendor-note: 保持
        display_name: Old
      do:
        - tick: {set: {value: 1}}
"""

    graph = _graph(source)
    renamed = edit_api.set_graph_display_name(
        graph,
        "/do/0/watch",
        "監視状態を詳細に確認する 🌙",
        current_source=source,
    )

    assert renamed.error is None
    renamed_graph = _graph(renamed.source)
    node = renamed_graph.node("/do/0/watch")
    assert node.name == "watch"
    assert node.display_name == "監視状態を詳細に確認する 🌙"
    assert "vendor-note: 保持" in renamed.source
    assert "mode: while" in renamed.source

    cleared = edit_api.set_graph_display_name(
        renamed_graph,
        node.pointer,
        " \t ",
        current_source=renamed.source,
    )
    assert cleared.error is None
    cleared_graph = _graph(cleared.source)
    assert cleared_graph.node(node.pointer).name == "watch"
    assert cleared_graph.node(node.pointer).display_name is None
    assert "vendor-note: 保持" in cleared.source
    assert "mode: while" in cleared.source
    assert "display_name:" not in cleared.source


def test_terminal_message_edit_adds_to_flow_document_and_preserves_other_source(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0} # keep\n"
        "evaluate: {language: jq, mode: strict}\n"
        "# keep this comment\n"
        "do:\n  - sample: {set: '${ 1 }'}\n"
    )
    settings = {
        "version": 1,
        "template": "Reviewed {{url}}\\n",
        "bindings": {"url": {"from": "${ $result.url }", "format": "text"}},
    }

    result = edit_api.set_graph_terminal_message(_graph(source), settings, current_source=source)

    assert result.error is None
    assert result.source is not None
    assert '"metadata": {"codexbridge-terminal-message"' in result.source
    assert "# keep this comment" in result.source
    import yaml

    parsed = yaml.safe_load(result.source)
    assert parsed["document"]["metadata"]["codexbridge-terminal-message"] == settings


def test_terminal_message_update_and_remove_keep_unrelated_metadata_source(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document:
  dsl: 1.0.3
  namespace: codexbridge
  name: x
  version: 1.0.0
  metadata:
    owner: team # retain metadata comment
    codexbridge-terminal-message:
      version: 1
      template: old
      bindings:
        url:
          from: "${ $result.url }"
          format: text # retain binding comment
evaluate: {language: jq, mode: strict}
do:
  - sample: {set: '${ 1 }'}
"""
    settings = {
        "version": 1,
        "template": "new {{url}}",
        "bindings": {"url": {"from": "${ $result.url }", "format": "text"}},
    }
    update = edit_api.set_graph_terminal_message(_graph(source), settings, current_source=source)
    assert update.source is not None
    assert "owner: team # retain metadata comment" in update.source
    assert "format: text # retain binding comment" in update.source
    assert "template: old" not in update.source
    assert 'template: "new {{url}}"' in update.source

    remove = edit_api.set_graph_terminal_message(
        _graph(update.source), None, current_source=update.source
    )
    assert remove.source is not None
    assert "codexbridge-terminal-message" not in remove.source
    assert "owner: team # retain metadata comment" in remove.source


def test_terminal_message_edit_rejects_stale_source(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = "document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}\ndo: []\n"
    result = edit_api.set_graph_terminal_message(
        _graph(source),
        {"version": 1, "template": "Done", "bindings": {}},
        current_source=source + "# newer\n",
    )
    assert result.source is None
    assert result.error == "stale_source"


def test_delete_refuses_explicit_then_or_switch_references(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - target:
      set: "${ 1 }"
  - route:
      then: target
  - branch:
      switch:
        - ready:
            when: "${ true }"
            then: target
"""
    result = edit_api.delete_graph_task(_graph(source), "/do/0/target", current_source=source)

    assert result.source is None
    assert result.error == "task_is_referenced"


def test_switch_case_read_and_target_edit_preserve_when_source(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - choose:
      switch:
        - ready:
            when: "${ .ready }"
            then: first
        - default:
            then: exit
  - first:
      set: "${ 1 }"
"""
    graph = _graph(source)
    cases = edit_api.list_switch_cases(graph, "/do/0/choose", current_source=source)
    assert [(case.name, case.when_expression, case.target) for case in cases] == [
        ("ready", "${ .ready }", "first"),
        ("default", None, "exit"),
    ]

    result = edit_api.set_switch_case_target(
        graph, "/do/0/choose", 0, "exit", current_source=source
    )

    assert result.error is None and result.source is not None
    assert 'when: "${ .ready }"' in result.source
    assert "then: exit" in result.source


def test_continuation_same_scope_targets_and_noop(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - first:
      set: "${ 1 }"
  - second:
      set: "${ 2 }"
"""
    graph = _graph(source)

    result = edit_api.set_graph_continuation(graph, "/do/0/first", "second", current_source=source)
    invalid = edit_api.set_graph_continuation(
        graph, "/do/0/first", "missing", current_source=source
    )
    noop = edit_api.set_graph_continuation(graph, "/do/0/first", "continue", current_source=source)

    assert result.error is None and result.source is not None
    assert 'then: "second"' in result.source
    assert invalid.error == "unknown_continuation_target"
    assert noop.error is None and noop.source == source


def test_templates_cover_ows_d5_child_and_loop_control_shapes(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    assert "set:" in edit_api.build_task_fragment("set-value", "set")
    assert "call: mock-job" in edit_api.build_task_fragment("call-task", "call")
    assert "do:" in edit_api.build_task_fragment("do-block", "do")
    assert "for:" in edit_api.build_task_fragment("for-loop", "for")
    assert "switch:" in edit_api.build_task_fragment("choice", "switch")
    assert "mode: while" in edit_api.build_task_fragment("while-loop", "while")
    assert "mode: repeat-until" in edit_api.build_task_fragment("repeat-loop", "repeat-until")
    assert "call: codexbridge-loop-control" in edit_api.build_task_fragment(
        "stop", "break", loop_is_d5=True
    )
    child = edit_api.build_task_fragment(
        "child",
        "child-workflow",
        definition_id="00000000-0000-4000-8000-000000000001",
        revision=2,
    )
    assert "call: codexbridge-workflow" in child
    assert "revision: 2" in child


def test_source_cas_empty_do_add_and_nonempty_flow_fallback(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do: [] # preserved
"""
    graph = _graph(source)
    fragment = edit_api.build_task_fragment("new-task", "set")
    stale = edit_api.add_graph_task(
        graph,
        "/do",
        fragment,
        after_node_pointer=None,
        current_source=source + "# newer\n",
    )
    added = edit_api.add_graph_task(
        graph, "/do", fragment, after_node_pointer=None, current_source=source
    )
    flow_source = source.replace("do: []", "do: [{old: {set: 1}}]")
    fallback = edit_api.add_graph_task(
        _graph(flow_source),
        "/do",
        fragment,
        after_node_pointer=None,
        current_source=flow_source,
    )

    assert stale.error == "stale_source"
    assert added.error is None and added.source is not None
    assert "# preserved" in added.source
    assert "new-task:" in added.source
    assert fallback.error == "flow_sequence_read_only"


def test_switch_cases_add_before_default_edit_condition_and_keep_one_nonempty_case(
    edit_api,
) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - choose:
      switch:
        - default:
            then: exit
"""
    graph = _graph(source)
    added = edit_api.add_switch_case(
        graph,
        "/do/0/choose",
        "ready",
        when_expression="${ .ready }",
        target="exit",
        current_source=source,
    )
    assert added.error is None and added.source is not None
    assert added.source.index("ready:") < added.source.index("default:")
    cases = edit_api.list_switch_cases(
        parse_workflow_definition_graph(added.source),
        "/do/0/choose",
        current_source=added.source,
    )
    assert [(case.name, case.is_default) for case in cases] == [("ready", False), ("default", True)]

    edited = edit_api.edit_switch_case(
        parse_workflow_definition_graph(added.source),
        "/do/0/choose",
        1,
        when_expression="${ .done }",
        target="exit",
        current_source=added.source,
    )
    assert edited.error is None and edited.source is not None
    assert 'when: "${ .done }"' in edited.source
    removed = edit_api.delete_switch_case(
        parse_workflow_definition_graph(edited.source),
        "/do/0/choose",
        0,
        current_source=edited.source,
    )
    assert removed.error is None and removed.source is not None
    last = edit_api.delete_switch_case(
        parse_workflow_definition_graph(removed.source),
        "/do/0/choose",
        0,
        current_source=removed.source,
    )
    assert last.error == "last_switch_case"


def test_partial_scope_and_ambiguous_boundary_are_limited_to_that_operation(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    source = """document: {dsl: 1.0.3, namespace: codexbridge, name: x, version: 1.0.0}
evaluate: {language: jq, mode: strict}
do:
  - group:
      do:
        - first: {set: "${ 1 }"}
        # owner of the next task is ambiguous
        - second: {set: "${ 2 }"}
  - malformed: scalar
"""
    graph = _graph(source)
    result = edit_api.move_graph_task(graph, "/do/0/group/do/1/second", "up", current_source=source)
    blocked_root = edit_api.add_graph_task(
        graph,
        "/do",
        edit_api.build_task_fragment("new", "set"),
        after_node_pointer=None,
        current_source=source,
    )
    assert result.error == "comment_boundary_ambiguous"
    assert blocked_root.error == "partial_scope"


def test_task_templates_validate_with_existing_ows_validator(edit_api) -> None:
    assert edit_api is not None, "workflow structure edit model is not implemented yet"
    import yaml

    from codex_bridge.console.workflow_definition_graph_edit import default_call_arguments_yaml
    from codex_bridge.workflows.contracts import DRAFT_2020_12, compile_contract
    from codex_bridge.workflows.interpreter import _validate_workflow_for_d6, validate_workflow
    from codex_bridge.workflows.structured_loops import compile_structured_loop_plan

    document = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "graph-template",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
    }
    for template in ("set", "call", "do", "switch"):
        fragment = edit_api.build_task_fragment(f"node-{template}", template)
        task_list = yaml.safe_load(fragment)
        definition = {**document, "do": task_list}
        validate_workflow(definition)

    object_schema = {"$schema": DRAFT_2020_12, "type": "object", "additionalProperties": False}
    contract = compile_contract(
        {
            "contract_version": 1,
            "input_schema": object_schema,
            "output_schema": object_schema,
            "variables": [
                {
                    "declaration_id": "counter",
                    "name": "counter",
                    "owner_scope": "workflow",
                    "value_schema": {"type": "integer"},
                    "sensitivity": "public",
                    "initial": 0,
                }
            ],
        }
    )
    for template in ("for", "while", "repeat-until"):
        task_list = yaml.safe_load(edit_api.build_task_fragment(f"loop-{template}", template))
        definition = {**document, "do": task_list}
        plan = compile_structured_loop_plan(definition, strict_contract=contract)
        assert plan.loops[0].mode == template

    job_fragment = edit_api.build_task_fragment("job", "call", call_target="codex-job")
    validate_workflow(
        {**document, "do": yaml.safe_load(job_fragment)},
        codex_job_live=True,
        max_live_codex_jobs=1,
    )
    for target in ("codexbridge-agent", "codexbridge-git", "codexbridge-variable"):
        arguments = default_call_arguments_yaml(target).replace(
            "replace-with-contract-declaration-id", "counter"
        )
        fragment = edit_api.build_task_fragment(
            f"call-{target}", "call", call_target=target, call_arguments_yaml=arguments
        )
        _validate_workflow_for_d6(
            {**document, "do": yaml.safe_load(fragment)},
            strict_contract=contract,
            max_live_codex_jobs=1,
        )

    git_arguments = (
        {"operation": "fetch", "remote": "origin"},
        {
            "operation": "inspect_branch",
            "remote": "origin",
            "branch_ref": "refs/heads/main",
        },
        {
            "operation": "create_branch",
            "branch_ref": "refs/heads/topic",
            "base_oid": "a" * 40,
        },
        {
            "operation": "switch_branch",
            "branch_ref": "refs/heads/topic",
            "expected_head": "a" * 40,
        },
    )
    for index, arguments in enumerate(git_arguments):
        fragment = edit_api.build_task_fragment(
            f"call-git-branch-{index}",
            "call",
            call_target="codexbridge-git",
            call_arguments_yaml=yaml.safe_dump(arguments, sort_keys=False),
        )
        _validate_workflow_for_d6(
            {**document, "do": yaml.safe_load(fragment)},
            strict_contract=contract,
            max_live_codex_jobs=1,
        )
