from __future__ import annotations

from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QFont, QInputMethodEvent
from PySide6.QtWidgets import QApplication

from codex_bridge.console.composer_widget import ComposerWidget
from tests.console_main_window_test_support import _application


def _show_composer(widget: ComposerWidget, width: int) -> QApplication:
    app = _application()
    widget.resize(width, 360)
    widget.show()
    app.processEvents()
    return app


def test_v2_composer_input_grows_to_six_visual_lines_and_shrinks_after_clear() -> None:
    _application()
    widget = ComposerWidget(presentation_mode="v2")
    try:
        app = _show_composer(widget, 900)
        input_box = widget.input
        line_height = input_box.fontMetrics().lineSpacing()
        empty_height = input_box.height()

        assert line_height <= empty_height <= line_height * 2 + 16

        input_box.setPlainText("\n".join(f"line {index}" for index in range(6)))
        app.processEvents()
        six_line_height = input_box.height()
        assert six_line_height >= empty_height + line_height * 4
        assert six_line_height <= line_height * 6 + 24

        input_box.setPlainText("x" * 50_000)
        app.processEvents()
        assert input_box.height() <= six_line_height + 2
        assert input_box.verticalScrollBar().maximum() > 0

        input_box.clear()
        app.processEvents()
        assert abs(input_box.height() - empty_height) <= 2
        assert input_box.verticalScrollBar().maximum() == 0
    finally:
        widget.close()


def test_v2_composer_recalculates_silent_restore_ime_font_and_width_changes() -> None:
    _application()
    widget = ComposerWidget(presentation_mode="v2")
    try:
        app = _show_composer(widget, 900)
        widget.set_prompt_text("restored line " * 300)
        app.processEvents()
        assert widget.input.verticalScrollBar().maximum() > 0

        widget.set_prompt_text("")
        app.processEvents()
        restored_empty_height = widget.input.height()

        ime_event = QInputMethodEvent("", [])
        ime_event.setCommitString("\n".join(f"committed {index}" for index in range(5)))
        QCoreApplication.sendEvent(widget.input, ime_event)
        app.processEvents()
        assert widget.input.height() > restored_empty_height
        assert widget.input.toPlainText().startswith("committed 0")

        font = QFont(widget.input.font())
        original_height = widget.input.height()
        font.setPointSizeF(font.pointSizeF() + 4)
        widget.input.setFont(font)
        app.processEvents()
        assert widget.input.height() > original_height

        font.setPointSizeF(font.pointSizeF() - 4)
        widget.input.setFont(font)
        widget.set_prompt_text("x" * 350)
        app.processEvents()
        wide_wrapped_height = widget.input.height()
        widget.resize(320, 360)
        app.processEvents()
        assert widget.input.height() > wide_wrapped_height
        assert widget.input.verticalScrollBar().maximum() > 0
    finally:
        widget.close()


def test_v2_composer_keeps_controls_reachable_and_attachment_row_collapses() -> None:
    _application()
    widget = ComposerWidget(presentation_mode="v2")
    try:
        widget.set_draft_mode(True)
        widget.set_model_options([("gpt-6.1-sol", "gpt-6.1-sol")], "gpt-6.1-sol", available=True)
        widget.set_effort_options([("extra high", "extra high")], "extra high")
        widget.set_access("danger-full-access")
        widget.set_stop_state(visible=True, enabled=True)
        widget.set_send_enabled(True)

        for width in (900, 420, 320, 204):
            app = _show_composer(widget, width)
            app.processEvents()

            assert widget.attachment_add_button.parentWidget() is widget.controls_container
            assert not widget.attachment_bar.isVisible()
            assert widget.controls_grid.rowCount() <= 2
            assert widget.cwd_container.isVisible()
            assert widget.selected_access == "danger-full-access"
            assert widget.selected_model == "gpt-6.1-sol"
            assert widget.selected_effort == "extra high"
            assert widget.send_button.isEnabled()
            assert widget.stop_button.isVisible() and widget.stop_button.isEnabled()
            assert widget.attachment_add_button.isVisible()
            assert not widget.status_label.isVisible()

            if width == 204:
                assert widget._ultra_compact_controls
                for control in (
                    widget.attachment_add_button,
                    widget.access_combo,
                    widget.model_combo,
                    widget.effort_combo,
                    widget.stop_button,
                    widget.send_button,
                ):
                    assert widget.controls_container.contentsRect().contains(control.geometry())

            if width == 900:
                row_controls = (
                    widget.attachment_add_button,
                    widget.access_combo,
                    widget.model_combo,
                    widget.effort_combo,
                    widget.stop_button,
                    widget.send_button,
                )
                assert len({control.geometry().center().y() for control in row_controls}) == 1

        widget.set_status("Request failed", error=True)
        assert widget.status_label.isVisible()
        assert widget.status_label.text() == "Request failed"
        assert widget.status_label.property("error") is True
        widget.set_status("")
        assert not widget.status_label.isVisible()

        widget.set_attachments(("fake-note.txt",))
        app.processEvents()
        assert widget.attachment_bar.isVisible()
        assert widget.attachment_bar.scroll_area.isVisible()

        widget.set_attachments(())
        app.processEvents()
        assert not widget.attachment_bar.isVisible()
    finally:
        widget.close()


def test_v1_composer_keeps_its_fixed_input_and_separate_attachment_control() -> None:
    _application()
    widget = ComposerWidget()
    try:
        assert widget.input.minimumHeight() == 70
        assert widget.input.maximumHeight() == 150
        assert widget.attachment_add_button.parentWidget() is widget.attachment_bar
    finally:
        widget.close()
