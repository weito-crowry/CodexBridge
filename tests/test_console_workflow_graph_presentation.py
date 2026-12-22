from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF

from codex_bridge.console.workflow_graph_presentation import (
    WORKFLOW_GRAPH_LAYOUT_GRID_SPACING,
    WORKFLOW_GRAPH_LAYOUT_ROW_SPACING,
    WORKFLOW_NODE_SHAPES,
    centered_node_left,
    default_node_shape,
    node_shape_path,
    shape_connection_points,
    shape_port_point,
    switch_parallel_branch_layout,
    switch_primary_edge_index,
    switch_two_branch_geometries,
    workflow_graph_layout_node_position,
    workflow_graph_layout_node_size,
    workflow_graph_layout_row_position,
    workflow_graph_layout_row_steps,
    workflow_node_display_label,
)


def test_default_shape_resolution_keeps_known_operations_and_unknown_fallback() -> None:
    assert default_node_shape("sample") == "rounded_rectangle"
    assert default_node_shape("unknown-operation") == "rounded_rectangle"
    assert default_node_shape("switch") == "diamond"
    assert default_node_shape("start") == "ellipse"
    assert default_node_shape("end") == "ellipse"
    assert default_node_shape("for") == "loop_start"
    assert default_node_shape("while", loop_mode="while") == "loop_start"
    assert default_node_shape("repeat-until", loop_mode="repeat-until") == "loop_start"
    assert default_node_shape("for", loop_mode="for", loop_end=True) == "loop_end"


def test_display_name_falls_back_for_missing_empty_or_whitespace_aliases() -> None:
    assert workflow_node_display_label("日本語の別名", "internal-task") == "日本語の別名"
    assert workflow_node_display_label(None, "internal-task") == "internal-task"
    assert workflow_node_display_label("", "internal-task") == "internal-task"
    assert workflow_node_display_label(" \t\n", "internal-task") == "internal-task"


def test_every_preset_uses_its_outline_for_bounds_and_hit_testing() -> None:
    width, height = 260.0, 100.0
    for shape in WORKFLOW_NODE_SHAPES:
        path = node_shape_path(shape, width, height)
        bounds = path.boundingRect()
        assert bounds == QRectF(1.0, 1.0, width - 2.0, height - 2.0)
        assert path.contains(QPointF(width / 2.0, height / 2.0))
        assert not path.contains(QPointF(0.0, 0.0))

    diamond = node_shape_path("diamond", width, height)
    assert not diamond.contains(QPointF(4.0, 4.0))
    loop_start = node_shape_path("loop_start", width, height)
    loop_end = node_shape_path("loop_end", width, height)
    assert not loop_start.contains(QPointF(1.0, 1.0))
    assert not loop_end.contains(QPointF(width - 1.0, height - 1.0))


def test_connection_points_lie_on_the_same_shape_paths_used_for_hit_testing() -> None:
    for source_shape in WORKFLOW_NODE_SHAPES:
        source_path = node_shape_path(source_shape, 260.0, 100.0)
        source_bounds = QRectF(30.0, 20.0, 260.0, 100.0)
        for target_shape in WORKFLOW_NODE_SHAPES:
            target_path = node_shape_path(target_shape, 220.0, 76.0)
            target_bounds = QRectF(420.0, 64.0, 220.0, 76.0)
            start, end = shape_connection_points(
                source_path, source_bounds, target_path, target_bounds
            )
            assert source_path.contains(start - source_bounds.topLeft())
            assert target_path.contains(end - target_bounds.topLeft())


def test_centered_node_positions_keep_different_widths_on_the_same_axis() -> None:
    center_x = 37.0
    widths = (218.0, 276.0, 250.0, 240.0)
    assert all(
        abs(centered_node_left(center_x, width) + width / 2.0 - center_x) < 0.01 for width in widths
    )


def test_initial_layout_dimensions_and_positions_use_the_standard_grid() -> None:
    assert WORKFLOW_GRAPH_LAYOUT_GRID_SPACING == 20
    assert WORKFLOW_GRAPH_LAYOUT_ROW_SPACING % WORKFLOW_GRAPH_LAYOUT_GRID_SPACING == 0
    assert workflow_graph_layout_node_size(218.0, 76.0) == (240.0, 80.0)
    assert workflow_graph_layout_node_size(276.0, 104.0) == (280.0, 120.0)

    position = workflow_graph_layout_node_position(-320.0, -13.0, 280.0)
    assert position == QPointF(-460.0, -20.0)
    assert position.x() + 280.0 / 2.0 == -320.0
    assert workflow_graph_layout_row_position(3) == 3 * WORKFLOW_GRAPH_LAYOUT_ROW_SPACING
    assert workflow_graph_layout_row_steps(120.0, 64.0) == 2


def test_switch_primary_edge_uses_existing_fallthrough_then_model_order() -> None:
    assert switch_primary_edge_index([]) is None
    assert switch_primary_edge_index(["branch"]) == 0
    assert switch_primary_edge_index(["branch", "branch"]) == 0
    assert switch_primary_edge_index(["branch", "fallthrough"]) == 1
    assert switch_primary_edge_index(["fallthrough", "branch"]) == 0


def test_switch_parallel_layout_requires_distinct_real_branch_paths_and_join() -> None:
    nodes = ("choose", "left", "right", "join", "after")
    edges = (
        ("choose", "left", "branch"),
        ("choose", "right", "fallthrough"),
        ("left", "join", "jump"),
        ("right", "join", "jump"),
        ("join", "after", "sequence"),
    )

    centers, groups = switch_parallel_branch_layout(nodes, edges, ("choose",), center_x=40.0)

    assert centers == {"right": 40.0, "left": 360.0}
    assert groups == (("left", "right"),)

    serial_centers, serial_groups = switch_parallel_branch_layout(
        nodes,
        (
            ("choose", "left", "branch"),
            ("choose", "right", "fallthrough"),
            ("left", "right", "sequence"),
            ("right", "join", "jump"),
            ("join", "after", "sequence"),
        ),
        ("choose",),
        center_x=40.0,
    )
    assert serial_centers == {}
    assert serial_groups == ()

    no_join_centers, no_join_groups = switch_parallel_branch_layout(
        nodes,
        (("choose", "left", "branch"), ("choose", "right", "fallthrough")),
        ("choose",),
        center_x=40.0,
    )
    assert no_join_centers == {}
    assert no_join_groups == ()


def test_two_switch_edges_use_bottom_and_side_vertices_for_same_target() -> None:
    source_path = node_shape_path("diamond", 280.0, 104.0)
    source_bounds = QRectF(-140.0, 0.0, 280.0, 104.0)
    target_path = node_shape_path("rounded_rectangle", 218.0, 76.0)
    target_bounds = QRectF(-109.0, 150.0, 218.0, 76.0)

    routes = switch_two_branch_geometries(
        source_path,
        source_bounds,
        ((target_path, target_bounds), (target_path, target_bounds)),
        ((), ()),
        primary_index=0,
    )

    bottom = shape_port_point(source_path, source_bounds, "bottom")
    right = shape_port_point(source_path, source_bounds, "right")
    assert (routes[0].start - bottom).manhattanLength() < 0.01
    assert (routes[1].start - right).manhattanLength() < 0.01
    assert (routes[0].end - routes[1].end).manhattanLength() > 1.0
    for route in routes:
        assert all(
            abs(start.x() - end.x()) < 0.01 or abs(start.y() - end.y()) < 0.01
            for start, end in zip(route.points, route.points[1:], strict=False)
        )
        assert target_path.contains(route.end - target_bounds.topLeft())


def test_two_switch_edges_route_an_upstream_target_around_intermediate_nodes() -> None:
    source_path = node_shape_path("diamond", 280.0, 104.0)
    source_bounds = QRectF(-140.0, 150.0, 280.0, 104.0)
    target_path = node_shape_path("rounded_rectangle", 218.0, 76.0)
    upstream = QRectF(-109.0, 20.0, 218.0, 76.0)
    downstream = QRectF(-109.0, 330.0, 218.0, 76.0)
    blocker = QRectF(-109.0, 270.0, 218.0, 48.0)

    routes = switch_two_branch_geometries(
        source_path,
        source_bounds,
        ((target_path, upstream), (target_path, downstream)),
        ((blocker, downstream), (blocker, upstream)),
        primary_index=0,
    )

    bottom = shape_port_point(source_path, source_bounds, "bottom")
    assert (routes[0].start - bottom).manhattanLength() < 0.01
    assert target_path.contains(routes[0].end - upstream.topLeft())
    side = shape_port_point(source_path, source_bounds, "right")
    assert (routes[1].start - side).manhattanLength() < 0.01
    for route, obstacles in (
        (routes[0], (blocker, downstream)),
        (routes[1], (blocker, upstream)),
    ):
        assert all(
            abs(start.x() - end.x()) < 0.01 or abs(start.y() - end.y()) < 0.01
            for start, end in zip(route.points, route.points[1:], strict=False)
        )
        assert all(
            not (
                abs(start.y() - end.y()) < 0.01
                and rect.top() - 3.0 <= start.y() <= rect.bottom() + 3.0
                and max(start.x(), end.x()) >= rect.left() - 3.0
                and min(start.x(), end.x()) <= rect.right() + 3.0
            )
            and not (
                abs(start.x() - end.x()) < 0.01
                and rect.left() - 3.0 <= start.x() <= rect.right() + 3.0
                and max(start.y(), end.y()) >= rect.top() - 3.0
                and min(start.y(), end.y()) <= rect.bottom() + 3.0
            )
            for start, end in zip(route.points, route.points[1:], strict=False)
            for rect in obstacles
        )
