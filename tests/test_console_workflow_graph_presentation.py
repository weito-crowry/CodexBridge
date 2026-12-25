from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF

from codex_bridge.console.workflow_graph_presentation import (
    WORKFLOW_GRAPH_LAYOUT_GRID_SPACING,
    WORKFLOW_GRAPH_LAYOUT_ROW_SPACING,
    WORKFLOW_NODE_SHAPES,
    _loop_marker_points,
    centered_node_left,
    default_node_shape,
    node_shape_path,
    shape_connection_points,
    shape_port_point,
    switch_parallel_branch_layout,
    switch_primary_edge_index,
    switch_two_branch_geometries,
    workflow_custom_port_anchor,
    workflow_edge_geometry_with_port_anchors,
    workflow_flow_edge_geometry,
    workflow_flow_switch_branch_geometries,
    workflow_graph_flow_direction_position,
    workflow_graph_layout_node_position,
    workflow_graph_layout_node_size,
    workflow_graph_layout_row_position,
    workflow_graph_layout_row_steps,
    workflow_graph_scope_endpoint_position,
    workflow_graph_scope_label_position,
    workflow_layout_edge_port_anchors,
    workflow_node_display_label,
    workflow_standard_port_anchor,
    workflow_standard_port_candidates,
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


def test_cardinal_and_real_vertex_ports_follow_every_non_square_shape_and_flow() -> None:
    width, height = 173.0, 79.0
    bounds = QRectF(37.0, 91.0, width, height)
    directions = ("top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top")
    for shape in WORKFLOW_NODE_SHAPES:
        for direction in directions:
            path = node_shape_path(shape, width, height, direction)
            candidates = workflow_standard_port_candidates(path, bounds, shape)
            aliases = {alias for candidate in candidates for alias in candidate.aliases}
            assert {
                "standard:north",
                "standard:east",
                "standard:south",
                "standard:west",
            } <= aliases
            for key in (
                "standard:north",
                "standard:east",
                "standard:south",
                "standard:west",
            ):
                anchor = workflow_standard_port_anchor(path, bounds, shape, key)
                assert anchor is not None
                assert path.contains(anchor.point - bounds.topLeft())
            if shape in {"ellipse", "rounded_rectangle"}:
                assert not any("standard:vertex:" in alias for alias in aliases)
            else:
                expected_count = 6 if shape in {"hexagon", "loop_start", "loop_end"} else 4
                assert (
                    sum(alias.startswith("standard:vertex:") for alias in aliases) == expected_count
                )


def test_vertex_aliases_collapse_into_cardinal_candidates_with_cardinal_priority() -> None:
    bounds = QRectF(0.0, 0.0, 176.0, 72.0)
    path = node_shape_path("hexagon", bounds.width(), bounds.height())
    candidates = workflow_standard_port_candidates(path, bounds, "hexagon")
    east = next(candidate for candidate in candidates if "standard:east" in candidate.aliases)
    west = next(candidate for candidate in candidates if "standard:west" in candidate.aliases)
    assert east.key == "standard:east"
    assert "standard:vertex:hexagon:2" in east.aliases
    assert west.key == "standard:west"
    assert "standard:vertex:hexagon:5" in west.aliases
    assert workflow_standard_port_anchor(path, bounds, "hexagon", "standard:vertex:hexagon:2") == (
        workflow_standard_port_anchor(path, bounds, "hexagon", "standard:east")
    )


def test_custom_port_ray_projects_to_outline_and_tracks_move_and_resize() -> None:
    shape = "diamond"
    first_bounds = QRectF(37.0, 91.0, 173.0, 79.0)
    first_path = node_shape_path(shape, first_bounds.width(), first_bounds.height())
    first = workflow_custom_port_anchor(first_path, first_bounds, 0.2, 0.8)
    assert first is not None
    first_local = first.point - first_bounds.topLeft()
    unit = first.outward / (first.outward.x() ** 2 + first.outward.y() ** 2) ** 0.5
    assert first_path.contains(first_local - unit * 0.5)
    assert not first_path.contains(first_local + unit * 0.5)

    moved_bounds = QRectF(137.0, 191.0, 173.0, 79.0)
    moved_path = node_shape_path(shape, moved_bounds.width(), moved_bounds.height())
    moved = workflow_custom_port_anchor(moved_path, moved_bounds, 0.2, 0.8)
    assert moved is not None
    assert moved.point - first.point == QPointF(100.0, 100.0)

    resized_bounds = QRectF(137.0, 191.0, 92.0, 156.0)
    resized_path = node_shape_path(shape, resized_bounds.width(), resized_bounds.height())
    resized = workflow_custom_port_anchor(resized_path, resized_bounds, 0.2, 0.8)
    assert resized is not None
    assert resized.point != moved.point
    resized_local = resized.point - resized_bounds.topLeft()
    resized_unit = resized.outward / (resized.outward.x() ** 2 + resized.outward.y() ** 2) ** 0.5
    assert resized_path.contains(resized_local - resized_unit * 0.5)
    assert not resized_path.contains(resized_local + resized_unit * 0.5)


def test_layout_endpoint_resolver_uses_raw_edge_key_scope_and_current_display_shape() -> None:
    edge_key = '["/do/0","/do/1","normal","",0]'
    port_id = "44444444-4444-4444-8444-444444444444"
    source_bounds = QRectF(0.0, 0.0, 176.0, 72.0)
    target_bounds = QRectF(310.0, 130.0, 176.0, 72.0)
    source_path = node_shape_path("hexagon", source_bounds.width(), source_bounds.height())
    target_path = node_shape_path("ellipse", target_bounds.width(), target_bounds.height())
    custom_ports = {"/do": {"/do/0": {port_id: {"u": 0.2, "v": 0.8}}}}
    overrides = {"/do": {edge_key: {"source": f"custom:{port_id}", "target": "standard:east"}}}
    source, target = workflow_layout_edge_port_anchors(
        scope_pointer="/do",
        edge_key=edge_key,
        display_endpoints=("/do/0", "/do/1"),
        custom_ports_by_scope=custom_ports,
        edge_endpoint_overrides_by_scope=overrides,
        source_path=source_path,
        source_bounds=source_bounds,
        source_shape="hexagon",
        target_path=target_path,
        target_bounds=target_bounds,
        target_shape="ellipse",
    )
    assert source == workflow_custom_port_anchor(source_path, source_bounds, 0.2, 0.8)
    assert target == workflow_standard_port_anchor(
        target_path, target_bounds, "ellipse", "standard:east"
    )

    wrong_scope = workflow_layout_edge_port_anchors(
        scope_pointer="/do/child",
        edge_key=edge_key,
        display_endpoints=("/do/0", "/do/1"),
        custom_ports_by_scope=custom_ports,
        edge_endpoint_overrides_by_scope=overrides,
        source_path=source_path,
        source_bounds=source_bounds,
        source_shape="hexagon",
        target_path=target_path,
        target_bounds=target_bounds,
        target_shape="ellipse",
    )
    assert wrong_scope == (None, None)

    mismatch = workflow_layout_edge_port_anchors(
        scope_pointer="/do",
        edge_key=edge_key,
        display_endpoints=("/do/0", "/do/1"),
        custom_ports_by_scope=custom_ports,
        edge_endpoint_overrides_by_scope={
            "/do": {edge_key: {"source": "standard:vertex:diamond:0", "target": "standard:east"}}
        },
        source_path=source_path,
        source_bounds=source_bounds,
        source_shape="hexagon",
        target_path=target_path,
        target_bounds=target_bounds,
        target_shape="ellipse",
    )
    assert mismatch[0] is None and mismatch[1] is not None


def test_layout_endpoint_resolver_uses_virtual_display_ids_as_custom_port_owners() -> None:
    edge_key = '["/do/0/loop/do/0/child","/do/0/loop/do/0/child","loop_repeat","next iteration",0]'
    loop_start = "@loop:/do/0/loop:start"
    loop_end = "@loop:/do/0/loop:end"
    scope_entry = "@scope:/do/0/loop/do:entry"
    scope_exit = "@scope:/do/0/loop/do:exit"
    start_port = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    end_port = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    entry_port = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    exit_port = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    bounds = QRectF(0.0, 0.0, 176.0, 72.0)
    path = node_shape_path("loop_start", bounds.width(), bounds.height())
    custom_ports = {
        "/do": {
            loop_start: {start_port: {"u": 0.2, "v": 0.8}},
            loop_end: {end_port: {"u": 0.8, "v": 0.2}},
        },
        "/do/0/loop/do": {
            scope_entry: {entry_port: {"u": 0.2, "v": 0.8}},
            scope_exit: {exit_port: {"u": 0.8, "v": 0.2}},
        },
    }
    loop_anchors = workflow_layout_edge_port_anchors(
        scope_pointer="/do",
        edge_key=edge_key,
        display_endpoints=(loop_end, loop_start),
        custom_ports_by_scope=custom_ports,
        edge_endpoint_overrides_by_scope={
            "/do": {edge_key: {"source": f"custom:{end_port}", "target": f"custom:{start_port}"}}
        },
        source_path=path,
        source_bounds=bounds,
        source_shape="loop_end",
        target_path=path,
        target_bounds=bounds,
        target_shape="loop_start",
    )
    assert loop_anchors == (
        workflow_custom_port_anchor(path, bounds, 0.8, 0.2),
        workflow_custom_port_anchor(path, bounds, 0.2, 0.8),
    )
    scope_anchors = workflow_layout_edge_port_anchors(
        scope_pointer="/do/0/loop/do",
        edge_key=edge_key,
        display_endpoints=(scope_exit, scope_entry),
        custom_ports_by_scope=custom_ports,
        edge_endpoint_overrides_by_scope={
            "/do/0/loop/do": {
                edge_key: {"source": f"custom:{exit_port}", "target": f"custom:{entry_port}"}
            }
        },
        source_path=path,
        source_bounds=bounds,
        source_shape="loop_end",
        target_path=path,
        target_bounds=bounds,
        target_shape="loop_start",
    )
    assert scope_anchors == (
        workflow_custom_port_anchor(path, bounds, 0.8, 0.2),
        workflow_custom_port_anchor(path, bounds, 0.2, 0.8),
    )


def test_explicit_edge_route_keeps_outline_arrow_tip_and_avoids_intermediate_node() -> None:
    source_bounds = QRectF(0.0, 0.0, 176.0, 72.0)
    target_bounds = QRectF(430.0, 0.0, 176.0, 72.0)
    source_path = node_shape_path("diamond", source_bounds.width(), source_bounds.height())
    target_path = node_shape_path(
        "rounded_rectangle", target_bounds.width(), target_bounds.height()
    )
    base = workflow_flow_edge_geometry(
        source_path,
        source_bounds,
        target_path,
        target_bounds,
        "left_to_right",
    )
    source_anchor = workflow_standard_port_anchor(
        source_path, source_bounds, "diamond", "standard:east"
    )
    target_anchor = workflow_standard_port_anchor(
        target_path, target_bounds, "rounded_rectangle", "standard:west"
    )
    assert source_anchor is not None and target_anchor is not None
    obstacle = QRectF(260.0, -35.0, 74.0, 150.0)
    geometry = workflow_edge_geometry_with_port_anchors(
        base,
        source_anchor,
        target_anchor,
        source_bounds,
        target_bounds,
        (source_bounds, obstacle, target_bounds),
    )
    assert (
        workflow_edge_geometry_with_port_anchors(
            base, None, None, source_bounds, target_bounds, (source_bounds, obstacle, target_bounds)
        )
        is base
    )
    assert geometry.start == source_anchor.point
    assert geometry.end == target_anchor.point
    assert target_path.contains(geometry.end - target_bounds.topLeft())
    assert (geometry.points[-1].x(), geometry.points[-1].y()) == (
        geometry.arrowhead.elementAt(0).x,
        geometry.arrowhead.elementAt(0).y,
    )
    for first, second in zip(geometry.points, geometry.points[1:], strict=False):
        if abs(first.x() - second.x()) < 0.01:
            x = first.x()
            low, high = sorted((first.y(), second.y()))
            assert not (
                obstacle.left() - 3.0 < x < obstacle.right() + 3.0
                and high > obstacle.top() - 3.0
                and low < obstacle.bottom() + 3.0
            )
        elif abs(first.y() - second.y()) < 0.01:
            y = first.y()
            low, high = sorted((first.x(), second.x()))
            assert not (
                obstacle.top() - 3.0 < y < obstacle.bottom() + 3.0
                and high > obstacle.left() - 3.0
                and low < obstacle.right() + 3.0
            )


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


def test_flow_direction_transforms_auto_positions_and_scope_markers_only() -> None:
    position = QPointF(-100.0, 280.0)
    horizontal = workflow_graph_flow_direction_position(position, 220.0, 80.0, "left_to_right")
    reverse = workflow_graph_flow_direction_position(position, 220.0, 80.0, "right_to_left")
    bottom = workflow_graph_flow_direction_position(position, 220.0, 80.0, "bottom_to_top")

    expected_horizontal_y = position.x() + (220.0 - 80.0) / 2.0
    assert horizontal.y() == expected_horizontal_y
    assert reverse.y() == expected_horizontal_y
    assert horizontal.x() > 0.0
    assert reverse.x() < 0.0
    assert bottom.x() == position.x()
    assert bottom.y() < 0.0
    assert (
        workflow_graph_flow_direction_position(position, 220.0, 80.0, "top_to_bottom") == position
    )

    bounds = QRectF(100.0, 200.0, 220.0, 80.0)
    assert (
        workflow_graph_scope_endpoint_position(bounds, "left_to_right", is_entry=True).x()
        < bounds.left()
    )
    assert (
        workflow_graph_scope_endpoint_position(bounds, "right_to_left", is_entry=True).x()
        > bounds.right()
    )
    assert (
        workflow_graph_scope_endpoint_position(bounds, "bottom_to_top", is_entry=True).y()
        > bounds.bottom()
    )
    marker = QPointF(20.0, 30.0)
    rtl_label = workflow_graph_scope_label_position(marker, (40.0, 16.0), "right_to_left")
    assert rtl_label.x() < marker.x()


def test_loop_marker_shapes_orient_with_flow_without_rotating_the_node() -> None:
    directions = ("top_to_bottom", "left_to_right", "right_to_left", "bottom_to_top")
    width, height = 137.0, 83.0
    for shape in ("loop_start", "loop_end"):
        paths = {
            direction: node_shape_path(shape, width, height, direction) for direction in directions
        }
        assert all(
            path.boundingRect() == QRectF(1.0, 1.0, width - 2.0, height - 2.0)
            for path in paths.values()
        )
        assert len(
            {
                tuple(
                    (path.elementAt(index).x, path.elementAt(index).y)
                    for index in range(path.elementCount())
                )
                for path in paths.values()
            }
        ) == len(directions)


def test_loop_start_and_end_points_are_six_vertex_flow_mirrors() -> None:
    width, height = 137.0, 83.0
    vertical_flows = ("top_to_bottom", "bottom_to_top")
    directions = (*vertical_flows, "left_to_right", "right_to_left")

    for direction in directions:
        start = _loop_marker_points("loop_start", width, height, direction)
        end = _loop_marker_points("loop_end", width, height, direction)
        start_vertices = {(round(x, 6), round(y, 6)) for x, y in start}
        end_vertices = {(round(x, 6), round(y, 6)) for x, y in end}
        assert len(start) == len(end) == 6
        assert len(start_vertices) == len(end_vertices) == 6

        if direction in vertical_flows:
            assert {(round(width - x, 6), round(y, 6)) for x, y in start} == start_vertices
            assert {(round(width - x, 6), round(y, 6)) for x, y in end} == end_vertices
            assert {(round(x, 6), round(height - y, 6)) for x, y in start} == end_vertices
        else:
            assert {(round(x, 6), round(height - y, 6)) for x, y in start} == start_vertices
            assert {(round(x, 6), round(height - y, 6)) for x, y in end} == end_vertices
            assert {(round(width - x, 6), round(y, 6)) for x, y in start} == end_vertices


def test_flow_edges_connect_directional_outline_ports_and_stay_orthogonal() -> None:
    source_path = node_shape_path("rounded_rectangle", 180.0, 80.0)
    target_path = node_shape_path("diamond", 180.0, 80.0)
    cases = (
        ("top_to_bottom", QRectF(0.0, 0.0, 180.0, 80.0), QRectF(0.0, 160.0, 180.0, 80.0)),
        ("left_to_right", QRectF(0.0, 0.0, 180.0, 80.0), QRectF(260.0, 0.0, 180.0, 80.0)),
        ("right_to_left", QRectF(260.0, 0.0, 180.0, 80.0), QRectF(0.0, 0.0, 180.0, 80.0)),
        ("bottom_to_top", QRectF(0.0, 160.0, 180.0, 80.0), QRectF(0.0, 0.0, 180.0, 80.0)),
    )
    for direction, source_bounds, target_bounds in cases:
        geometry = workflow_flow_edge_geometry(
            source_path, source_bounds, target_path, target_bounds, direction
        )
        assert source_path.contains(geometry.start - source_bounds.topLeft())
        assert target_path.contains(geometry.end - target_bounds.topLeft())
        assert all(
            abs(start.x() - end.x()) < 0.01 or abs(start.y() - end.y()) < 0.01
            for start, end in zip(geometry.points, geometry.points[1:], strict=False)
        )


def test_switch_trunk_and_branches_follow_horizontal_flow() -> None:
    source_path = node_shape_path("diamond", 180.0, 80.0)
    target_path = node_shape_path("rounded_rectangle", 180.0, 80.0)
    source_bounds = QRectF(0.0, 0.0, 180.0, 80.0)
    target_bounds = (
        QRectF(300.0, -120.0, 180.0, 80.0),
        QRectF(300.0, 0.0, 180.0, 80.0),
        QRectF(300.0, 120.0, 180.0, 80.0),
    )
    trunk, split, branches = workflow_flow_switch_branch_geometries(
        source_path,
        source_bounds,
        tuple((target_path, bounds) for bounds in target_bounds),
        "left_to_right",
        shared_trunk=True,
    )
    assert split.x() > trunk.x()
    assert len(branches) == 3
    assert all(branch.start == split for branch in branches)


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
