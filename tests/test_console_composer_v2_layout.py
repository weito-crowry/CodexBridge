from __future__ import annotations

from dataclasses import fields, replace

from PySide6.QtCore import QCoreApplication, QEvent, QPoint
from PySide6.QtGui import QFont, QInputMethodEvent
from PySide6.QtWidgets import QApplication

from codex_bridge.console.composer_widget import ComposerWidget
from codex_bridge.console.history_data import TimelineEntry
from tests.console_main_window_test_support import _application
from tests.test_console_v2_main_window import FakeSettings, _window


def _show_composer(widget: ComposerWidget, width: int) -> QApplication:
    app = _application()
    widget.resize(width, 360)
    widget.show()
    app.processEvents()
    return app


def _close_fake_v2_window(window, runtime, app: QApplication) -> None:
    if not runtime._exit_finished:
        if runtime._exit_callbacks is not None:
            runtime._exit_callbacks = replace(runtime._exit_callbacks, prepare_exit=None)
        runtime._detached_launch_started = False
        runtime._control_token = None
        runtime._bridge_ready = False
        runtime._app_server_ready = False
        runtime._runtime_state = "unavailable"
        runtime._bridge_transition = False
        runtime._restart_after_settings_apply = False
        runtime.request_sigint()
        runtime._on_signal_tick()
    assert runtime._exit_finished
    if runtime.timers is not None:
        for timer_field in fields(runtime.timers):
            timer = getattr(runtime.timers, timer_field.name)
            if hasattr(timer, "stop"):
                timer.stop()
    window.hide()
    window.deleteLater()
    runtime.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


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
        widget.set_prompt_text("x" * 250)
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
        widget.options_button.click()

        for width in (900, 420, 320, 204):
            app = _show_composer(widget, width)
            app.processEvents()

            assert widget.input_bar_layout.indexOf(widget.attachment_add_button) >= 0
            assert widget.input_bar_layout.indexOf(widget.input) >= 0
            assert widget.input_bar_layout.indexOf(widget.send_button) >= 0
            assert widget.input_bar_layout.indexOf(widget.stop_button) >= 0
            assert not widget.attachment_bar.isVisible()
            assert widget.controls_container.isVisible()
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
                assert widget.controls_grid.rowCount() == 3
                for control in (widget.access_combo, widget.model_combo, widget.effort_combo):
                    assert widget.controls_container.contentsRect().contains(control.geometry())

            if width == 900:
                assert widget.controls_container.minimumHeight() == 30
                row_controls = (
                    widget.attachment_add_button,
                    widget.input,
                    widget.stop_button,
                    widget.send_button,
                )
                assert (
                    len(
                        {
                            control.mapTo(widget, control.rect().center()).y()
                            for control in row_controls
                        }
                    )
                    == 1
                )
            elif width == 420:
                assert widget.controls_container.minimumHeight() == 30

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

        widget.new_thread_button.hide()
        widget.set_cwd_options(
            (r"C:\ui7-fake-data\workspace",),
            r"C:\ui7-fake-data\workspace",
        )
        widget.set_attachments(("fake-note.txt",))
        widget.setFixedHeight(240)
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
        app.processEvents()
        widget.options_button.setChecked(True)
        app.processEvents()
        assert widget._ultra_compact_controls
        assert widget.attachment_bar.isVisible()
        for control in (widget.access_combo, widget.model_combo, widget.effort_combo):
            assert widget.controls_container.contentsRect().contains(control.geometry())
        assert widget.input.width() >= 48
    finally:
        widget.close()


def test_v2_composer_puts_input_actions_in_one_bar_and_reveals_settings_on_demand() -> None:
    app = _application()
    widget = ComposerWidget(presentation_mode="v2")
    try:
        widget.set_draft_mode(True)
        widget.set_model_options([("gpt-6.1-sol", "gpt-6.1-sol")], "gpt-6.1-sol", available=True)
        widget.set_effort_options([("high", "high")], "high")
        widget.set_access("danger-full-access")
        widget.set_send_enabled(True)
        widget.set_stop_state(visible=True, enabled=False)
        _show_composer(widget, 900)

        assert widget.target_label.isHidden()
        assert widget.composer_surface.isVisible()
        assert widget.input_bar_layout.indexOf(widget.attachment_add_button) >= 0
        assert widget.input_bar_layout.indexOf(widget.input) >= 0
        assert widget.input_bar_layout.indexOf(widget.send_button) >= 0
        assert widget.input_bar_layout.indexOf(widget.stop_button) >= 0
        row_centers = {
            control.mapTo(widget, control.rect().center()).y()
            for control in (
                widget.attachment_add_button,
                widget.input,
                widget.send_button,
                widget.stop_button,
            )
        }
        assert len(row_centers) == 1
        assert widget.send_button.isEnabled()
        assert widget.stop_button.isVisible() and not widget.stop_button.isEnabled()
        assert not widget.access_combo.isVisible()
        assert not widget.model_combo.isVisible()
        assert not widget.effort_combo.isVisible()
        assert "Full Access" in widget.option_summary_label.text()
        assert "gpt-6.1-sol" in widget.option_summary_label.text()
        assert "high" in widget.option_summary_label.text()

        widget.options_button.click()
        app.processEvents()
        assert widget.controls_container.isVisible()
        assert all(
            control.isVisible()
            for control in (widget.access_combo, widget.model_combo, widget.effort_combo)
        )

        widget.resize(220, 360)
        widget.set_prompt_text("この画面構成を確認しています。")
        app.processEvents()
        assert widget.input.width() >= 48
        assert widget.input.verticalScrollBar().maximum() == 0
        input_bottom = widget.input.mapTo(widget, QPoint(0, 0)).y() + widget.input.height()
        options_top = widget.options_button.mapTo(widget, QPoint(0, 0)).y()
        assert input_bottom <= options_top
        assert not widget.option_summary_label.isVisible()
        assert "Access: Full Access" in widget.options_button.accessibleDescription()
        assert widget.access_combo.isVisible()
        assert widget.controls_grid.rowCount() >= 2
        assert widget.send_button.accessibleName() == "Send"
        assert widget.stop_button.accessibleName() == "Stop"
    finally:
        widget.close()


def test_v1_composer_keeps_its_fixed_input_and_separate_attachment_control() -> None:
    _application()
    widget = ComposerWidget()
    try:
        assert widget.input.minimumHeight() == 70
        assert widget.input.maximumHeight() == 150
        assert widget.attachment_add_button.parentWidget() is widget.attachment_bar
        assert widget.send_button.accessibleName() == ""
        assert widget.send_button.toolTip() == ""
        assert widget.stop_button.accessibleName() == ""
        assert widget.stop_button.toolTip() == ""
    finally:
        widget.close()


def test_v2_workspace_keeps_narrow_draft_attachment_controls_inside_container() -> None:
    app = _application()
    settings = FakeSettings()
    settings.values["language"] = "en"
    settings.values["appearance/mode"] = "Light"
    window, _client, runtime, _probe, _settings = _window("v2", appearance_settings=settings)
    try:
        window._thread_page.thread_title_label.setText("Synthetic UI7 preview thread")
        window._history_pane.set_timeline(
            (
                TimelineEntry(
                    "synthetic-turn",
                    "synthetic-item",
                    "Message",
                    "User",
                    "Synthetic history content for layout review.",
                    None,
                    (),
                ),
            )
        )
        window.show()
        app.processEvents()
        window.resize(420, 540)
        app.processEvents()

        composer = window.composer_widget
        fake_workspace = r"C:\ui7-fake-data\workspace"
        composer.set_draft_mode(True)
        composer.set_cwd_options((fake_workspace,), fake_workspace)
        composer.set_model_options([("gpt-6.1-sol", "gpt-6.1-sol")], "gpt-6.1-sol", available=True)
        composer.set_effort_options([("extra high", "extra high")], "extra high")
        composer.set_access("danger-full-access")
        composer.set_attachments((r"C:\ui7-fake-data\preview-note.txt",))
        composer.set_send_enabled(True)
        composer.set_stop_state(visible=False, enabled=False)
        composer.options_button.click()

        QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
        app.processEvents()

        assert composer.width() == 204
        assert composer.attachment_bar.isVisible()
        assert composer.cwd_container.isVisible()
        assert composer._ultra_compact_controls
        assert composer.options_button.isChecked()
        for control in (composer.access_combo, composer.model_combo, composer.effort_combo):
            assert composer.controls_container.contentsRect().contains(control.geometry())
        assert composer.input.width() >= 48
        assert window._history_pane._scroll.viewport().height() > 0
    finally:
        _close_fake_v2_window(window, runtime, app)
