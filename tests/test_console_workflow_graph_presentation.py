from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF

from codex_bridge.console.workflow_graph_presentation import (
    WORKFLOW_NODE_SHAPES,
    default_node_shape,
    node_shape_path,
    shape_connection_points,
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
