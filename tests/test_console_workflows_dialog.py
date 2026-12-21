from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from codex_bridge.console.i18n import initialize_language
from codex_bridge.console.workflows_dialog import (
    StartWorkflowDialog,
    WorkflowManagementDialog,
    workflow_error_message,
    workflow_status_label,
)


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def test_workflow_management_dialog_lists_short_ids_and_emits_selected_full_id(
    fake_clipboard,
) -> None:
    _app()
    dialog = WorkflowManagementDialog()
    selected: list[str] = []
    dialog.workflow_selected.connect(selected.append)
    first_id = "workflow-1234567890-abcdefghijkl"
    second_id = "workflow-second-1234567890"

    dialog.set_workflows(
        [
            {
                "workflow_id": first_id,
                "status": "needs_reconciliation",
                "created_at": "2026-11-11T01:00:00Z",
                "updated_at": "2026-11-11T01:02:00Z",
            },
            {
                "workflow_id": second_id,
                "status": "running",
                "created_at": "2026-11-10T01:00:00Z",
                "updated_at": "2026-11-10T01:02:00Z",
            },
        ]
    )

    assert dialog.workflow_list.count() == 2
    assert first_id not in dialog.workflow_list.item(0).text()
    assert any(
        text in dialog.workflow_list.item(0).text().lower()
        for text in ("status check required", "要状態確認")
    )
    assert dialog.selected_workflow_id == first_id
    assert selected == [first_id]
    dialog.copy_button.click()
    assert fake_clipboard.text() == first_id
    dialog.workflow_list.setCurrentRow(1)
    assert dialog.selected_workflow_id == second_id
    assert selected[-1] == second_id


def test_workflow_summary_labels_unverified_status_instead_of_claiming_authority() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    dialog.set_workflows(
        [
            {
                "workflow_id": "workflow-summary",
                "status": "unknown",
                "status_verified": False,
                "created_at": "created",
                "updated_at": "updated",
            }
        ]
    )
    row_text = dialog.workflow_list.item(0).text()
    assert "Status not verified" in row_text
    assert "Workflow status: unknown" not in row_text
    dialog.close()


@pytest.mark.parametrize(
    ("status", "business_status", "expected_labels"),
    [
        ("succeeded", "BLOCKED", ("Business failed", "業務失敗")),
        ("succeeded", "SUCCEEDED", ("Success", "成功")),
        ("succeeded", "READY_FOR_REVIEW", ("Success", "成功")),
        (
            "succeeded",
            None,
            ("Workflow completed (business status not set)", "ワークフローは正常終了"),
        ),
        ("succeeded", "UNKNOWN", ("Status not verified", "状態は未検証です")),
        ("failed", "BLOCKED", ("Abnormal termination", "異常終了")),
        ("failed", None, ("Abnormal termination", "異常終了")),
        ("needs_reconciliation", None, ("Status check required", "要状態確認")),
        ("interrupted", None, ("Interrupted", "中断")),
        ("unknown", None, ("Unknown", "不明")),
    ],
)
def test_workflow_status_projection_matches_between_list_and_detail(
    status: str,
    business_status: str | None,
    expected_labels: tuple[str, str],
) -> None:
    _app()
    dialog = WorkflowManagementDialog()
    workflow_id = "workflow-status-projection"
    row = {
        "workflow_id": workflow_id,
        "status": status,
        "business_status": business_status,
        "status_verified": True,
        "created_at": "created",
        "updated_at": "updated",
    }
    dialog.set_workflows([row])
    dialog.set_detail(row)

    list_item = dialog.workflow_list.item(0)
    assert list_item is not None
    assert any(label in list_item.text() for label in expected_labels)
    assert any(label in dialog.detail_labels["status"].text() for label in expected_labels)
    dialog.close()


def test_missing_business_status_shows_lifecycle_success_only() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    workflow_id = "workflow-business-unverified"
    row = {
        "workflow_id": workflow_id,
        "status": "succeeded",
        "status_verified": True,
        "created_at": "created",
        "updated_at": "updated",
    }
    dialog.set_workflows([row])
    dialog.set_detail(row)

    list_item = dialog.workflow_list.item(0)
    assert list_item is not None
    assert "Workflow completed (business status not set)" in list_item.text()
    assert "Workflow completed (business status not set)" in dialog.detail_labels["status"].text()
    assert any(
        label in dialog.detail_labels["business_status"].text()
        for label in ("Business status: not set", "業務状態: 未設定")
    )
    dialog.close()


def test_unverified_success_without_business_status_remains_unverified() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    dialog.set_workflows(
        [
            {
                "workflow_id": "workflow-unverified-success",
                "status": "succeeded",
                "business_status": None,
                "status_verified": False,
            }
        ]
    )

    item = dialog.workflow_list.item(0)
    assert item is not None
    assert "Status not verified" in item.text()
    assert "Workflow completed (business status not set)" not in item.text()
    dialog.close()


def test_workflow_management_dialog_updates_rows_by_id_without_clearing_selection_or_result() -> (
    None
):
    _app()
    dialog = WorkflowManagementDialog()
    first_id = "workflow-first"
    rows = [
        {
            "workflow_id": first_id,
            "status": "running",
            "created_at": "created",
            "updated_at": "updated",
        },
        {
            "workflow_id": "workflow-second",
            "status": "queued",
            "created_at": "created",
            "updated_at": "updated",
        },
    ]
    selected: list[str] = []
    dialog.workflow_selected.connect(selected.append)

    dialog.set_workflows(rows)
    dialog.set_detail(
        {
            "workflow_id": first_id,
            "status": "running",
            "max_live_codex_jobs": 2,
            "jobs": [{"job_id": "job-first", "task_identity": "do[0]", "state": "RUNNING"}],
        }
    )
    dialog.set_result({"result": {"final_text": "previous result"}, "value": "visible"})
    items = [dialog.workflow_list.item(index) for index in range(dialog.workflow_list.count())]
    second_text = items[1].text()
    detail_status = dialog.detail_labels["status"].text()
    job_item = dialog.job_list.item(0)
    final_text = dialog.final_text_view.toPlainText()
    result_json = dialog.result_json.toPlainText()

    changed_rows = [dict(row) for row in rows]
    changed_rows[0]["status"] = "succeeded"
    changed_rows[0]["updated_at"] = "updated later"
    dialog.set_workflows(changed_rows)

    assert dialog.workflow_list.item(0) is items[0]
    assert dialog.workflow_list.item(1) is items[1]
    assert "Workflow completed (business status not set)" in items[0].text()
    assert "updated later" in items[0].text()
    assert items[1].text() == second_text
    assert dialog.selected_workflow_id == first_id
    assert selected == [first_id]
    assert dialog.detail_labels["status"].text() == detail_status
    assert dialog.job_list.item(0) is job_item
    assert dialog.final_text_view.toPlainText() == final_text
    assert dialog.result_json.toPlainText() == result_json
    dialog.close()


def test_workflow_dialog_graph_tab_is_read_only_and_preserves_result_selection() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    workflow_ids = ["workflow-one", "workflow-two"]
    dialog.set_workflows(
        [{"workflow_id": workflow_id, "status": "running"} for workflow_id in workflow_ids]
    )
    dialog.set_result({"result": {"final_text": "result stays visible"}})
    original_result_view = dialog.final_text_view
    visibility: list[bool] = []
    dialog.graph_visibility_changed.connect(visibility.append)

    assert dialog.result_tabs.currentIndex() == 0
    assert not dialog.graph_tab_active
    assert dialog.selected_workflow_id == "workflow-one"
    assert dialog.graph_v2_widget.detail_tabs.isHidden() is False
    assert dialog.graph_v2_widget.details_toggle_button.isHidden()
    dialog.result_tabs.setCurrentIndex(1)

    assert dialog.graph_tab_active
    assert visibility == [True]
    assert dialog.selected_workflow_id == "workflow-one"
    assert dialog.final_text_view is original_result_view
    assert "result stays visible" in dialog.final_text_view.toPlainText()
    dialog.result_tabs.setCurrentIndex(1)
    assert visibility == [True]
    dialog.workflow_list.setCurrentRow(1)
    assert dialog.selected_workflow_id == "workflow-two"
    assert dialog.graph_widget.snapshot_identity is None

    dialog.clear_selection()
    assert dialog.selected_workflow_id is None
    assert dialog.graph_widget.snapshot_identity is None
    dialog.result_tabs.setCurrentIndex(0)
    assert visibility == [True, False]


def test_workflow_management_dialog_displays_details_and_redacts_result_secrets() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    workflow_id = "workflow-1234567890-abcdefghijkl"
    dialog.set_workflows(
        [
            {
                "workflow_id": workflow_id,
                "status": "succeeded",
                "created_at": "now",
                "updated_at": "now",
            }
        ]
    )
    detail = {
        "workflow_id": workflow_id,
        "status": "succeeded",
        "created_at": "created",
        "updated_at": "updated",
        "worker_state": "succeeded",
        "terminal": True,
        "job_id": "job-1",
        "thread_id": "thread-1",
    }

    dialog.set_detail(detail)
    dialog.set_result(
        {
            "result": {
                "result": {
                    "result": {
                        "final_text": (
                            "done C:\\private\\notes.txt with Bearer abcdef "
                            "Authorization: Bearer xyz /home/private/file"
                        )
                    }
                }
            },
            "workspace_root": "C:\\private\\workspace",
            "authorization": "Bearer abcdef",
            "value": "normal result",
        }
    )

    assert dialog.detail_labels["workflow_id"].text() == workflow_id
    assert dialog.detail_labels["job_id"].text() == "job-1"
    assert dialog.detail_labels["thread_id"].text() == "thread-1"
    assert dialog.detail_labels["terminal"].text() in {"Yes", "はい"}
    assert dialog.result_button.isEnabled()
    assert "done" in dialog.final_text_view.toPlainText()
    assert "C:\\private" not in dialog.final_text_view.toPlainText()
    assert "abcdef" not in dialog.final_text_view.toPlainText()
    assert "C:\\private" not in dialog.result_json.toPlainText()
    assert "/home/private" not in dialog.result_json.toPlainText()
    assert "Authorization: Bearer" not in dialog.result_json.toPlainText()
    assert "abcdef" not in dialog.result_json.toPlainText()
    assert "normal result" in dialog.result_json.toPlainText()


def test_workflow_management_dialog_projects_only_two_job_identifiers_and_states() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    detail = {
        "workflow_id": "workflow-safe-123",
        "status": "running",
        "max_live_codex_jobs": 2,
        "jobs": [],
    }

    dialog.set_detail(detail)
    assert not dialog.jobs_group.isHidden()
    assert dialog.job_list.count() == 0

    detail["jobs"] = [
        {
            "job_id": "job-first-123",
            "task_identity": "do[0].first",
            "state": "SUCCEEDED",
            "thread_id": "thread-first-123",
            "turn_id": "turn-first-123",
            "request_json": {"prompt": "private prompt text", "token": "private-token"},
            "workspace_root": "C:\\private\\workspace",
        },
        {
            "job_id": "job-second-123",
            "task_identity": "do[1].second",
            "state": "RUNNING",
            "thread_id": "thread-second-123",
            "turn_id": "turn-second-123",
            "credential": "private-credential",
            "request_json": {"prompt": "second private prompt"},
        },
        {
            "job_id": "job-third-should-not-display",
            "task_identity": "do[2].third",
            "state": "FAILED",
        },
    ]
    dialog.set_detail(detail)

    assert dialog.job_list.count() == 2
    assert all(
        len(dialog.job_list.item(index).text()) <= 768 for index in range(dialog.job_list.count())
    )
    displayed = "\n".join(
        dialog.job_list.item(index).text() for index in range(dialog.job_list.count())
    )
    assert "do[0].first" in displayed
    assert "SUCCEEDED" in displayed
    assert "job-first-123" in displayed
    assert "thread-first-123" in displayed
    assert "turn-first-123" in displayed
    assert "do[1].second" in displayed
    assert "RUNNING" in displayed
    for secret in (
        "private prompt text",
        "private-token",
        "private-credential",
        "C:\\private\\workspace",
        "job-third-should-not-display",
    ):
        assert secret not in displayed


def test_workflow_management_dialog_hides_non_two_job_details_and_sanitizes_job_text() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    detail = {"workflow_id": "workflow-safe", "status": "running"}
    dialog.set_detail(detail)
    assert dialog.jobs_group.isHidden()
    assert dialog.job_list.count() == 0

    detail.update(
        {
            "max_live_codex_jobs": 2,
            "jobs": [
                {
                    "job_id": "<script>alert(1)</script>",
                    "task_identity": "do[0].first\nforged row",
                    "state": "<img src=x>",
                    "thread_id": "thread-safe",
                    "turn_id": "turn-safe",
                }
            ],
        }
    )
    dialog.set_detail(detail)
    assert dialog.job_list.count() == 1
    displayed = dialog.job_list.item(0).text()
    assert "<script>" not in displayed
    assert "<img" not in displayed
    assert "forged row" not in displayed
    assert any(text in displayed for text in ("Unknown", "不明"))


@pytest.mark.parametrize(
    "state", ["PREPARED", "MAYBE_SENT", "ACCEPTED", "RUNNING", "SUCCEEDED", "FAILED"]
)
def test_workflow_management_dialog_preserves_known_codex_job_states(state: str) -> None:
    _app()
    dialog = WorkflowManagementDialog()
    dialog.set_detail(
        {
            "workflow_id": "workflow-state",
            "status": "running",
            "max_live_codex_jobs": 2,
            "jobs": [{"task_identity": "do[0].first", "state": state}],
        }
    )

    assert dialog.job_list.count() == 1
    assert state in dialog.job_list.item(0).text()


@pytest.mark.parametrize(
    ("path", "fragments"),
    [
        (r"C:\Users\Jane Doe\private.yaml", ("Jane", "Doe", "private.yaml")),
        ("/home/田中 太郎/仕事/秘密.yaml", ("田中", "太郎", "仕事", "秘密.yaml")),
        (
            r"\\server.example\Shared Files\secret.yaml",
            ("server.example", "Shared Files", "secret.yaml"),
        ),
        ("file:///C:/Users/Jane%20Doe/secret.yaml", ("Jane%20Doe", "secret.yaml")),
    ],
)
def test_result_redaction_hides_path_fragments_with_spaces_and_unicode(
    path: str, fragments: tuple[str, ...]
) -> None:
    _app()
    dialog = WorkflowManagementDialog()
    dialog.set_result({"final_text": f"Generated from {path} successfully"})

    displayed = dialog.result_json.toPlainText() + dialog.final_text_view.toPlainText()

    assert "Generated from" in displayed
    assert all(fragment not in displayed for fragment in fragments)
    dialog.close()


def test_workflow_management_dialog_caps_list_at_fifty_rows() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    rows = [
        {
            "workflow_id": f"workflow-{index}",
            "status": "queued",
            "created_at": "now",
            "updated_at": "now",
        }
        for index in range(55)
    ]

    dialog.set_workflows(rows)

    assert dialog.workflow_list.count() == 50


def test_workflow_management_dialog_deduplicates_and_hides_unsafe_workflow_ids() -> None:
    _app()
    dialog = WorkflowManagementDialog()
    dialog.set_workflows(
        [
            {"workflow_id": "workflow-safe", "status": "queued"},
            {"workflow_id": "workflow-safe", "status": "succeeded"},
            {"workflow_id": r"C:\private\workflow-secret", "status": "running"},
            {"workflow_id": "Bearer private-token", "status": "running"},
            {"workflow_id": "workflow-bad\nidentifier", "status": "running"},
        ]
    )

    assert dialog.workflow_list.count() == 1
    assert dialog.workflow_list.item(0).data(Qt.ItemDataRole.UserRole) == "workflow-safe"
    assert "private" not in dialog.workflow_list.item(0).text()
    dialog.close()


def test_start_workflow_dialog_validates_yaml_and_workspace_and_reuses_request_on_retry(
    tmp_path: Path,
) -> None:
    _app()
    yaml_file = tmp_path / "approved.yaml"
    yaml_file.write_bytes(b"name: fixed\n")
    dialog = StartWorkflowDialog((str(tmp_path),))
    sent: list[tuple[str, dict[str, object]]] = []
    dialog.submitted.connect(lambda request_id, payload: sent.append((request_id, payload)))

    dialog.yaml_path_edit.setText(str(yaml_file))
    dialog.workspace_path_edit.setText(str(tmp_path))

    assert dialog.submit_button.isEnabled()
    assert dialog.job_count_combo.currentData() == 1
    assert "approved.yaml" in dialog.preview_label.text()
    assert str(tmp_path.resolve()) in dialog.preview_label.text()
    assert "name: fixed" not in dialog.preview_label.text()
    dialog.submit_button.click()
    assert len(sent) == 1
    request_id, payload = sent[0]
    assert len(request_id) == 36
    assert payload == {
        "client_request_id": request_id,
        "workflow_yaml": "name: fixed\n",
        "input": {},
        "workspace_root": str(tmp_path.resolve()),
    }
    assert not dialog.yaml_path_edit.isEnabled()
    assert not dialog.job_count_combo.isEnabled()

    dialog.show_request_failure("timeout", outcome_unknown=True, retry_allowed=True)
    assert any(text in dialog.error_label.text().lower() for text in ("unknown", "確認できません"))
    assert not dialog.retry_button.isHidden()
    assert dialog.cancel_button.isEnabled()
    dialog.retry_button.click()

    assert sent == [(request_id, payload), (request_id, payload)]


def test_start_workflow_dialog_two_job_opt_in_is_frozen_and_retried_unchanged(
    tmp_path: Path,
) -> None:
    _app()
    yaml_file = tmp_path / "two-jobs.yaml"
    yaml_file.write_bytes(b"name: two-jobs\n")
    dialog = StartWorkflowDialog((str(tmp_path),))
    sent: list[tuple[str, dict[str, object]]] = []
    dialog.submitted.connect(lambda request_id, payload: sent.append((request_id, payload)))
    dialog.yaml_path_edit.setText(str(yaml_file))
    dialog.workspace_path_edit.setText(str(tmp_path))
    dialog.job_count_combo.setCurrentIndex(dialog.job_count_combo.findData(2))

    dialog.submit_button.click()
    request_id, payload = sent[0]
    assert payload == {
        "client_request_id": request_id,
        "workflow_yaml": "name: two-jobs\n",
        "input": {},
        "workspace_root": str(tmp_path.resolve()),
        "max_live_codex_jobs": 2,
    }
    assert not dialog.job_count_combo.isEnabled()

    dialog.show_request_failure("timeout", outcome_unknown=True, retry_allowed=True)
    dialog.retry_button.click()
    assert sent == [(request_id, payload), (request_id, payload)]
    assert not dialog.job_count_combo.isEnabled()


@pytest.mark.parametrize("close_via", ["button", "window"])
@pytest.mark.parametrize(
    ("answer", "expected_visible"),
    [
        (QMessageBox.StandardButton.Yes, False),
        (QMessageBox.StandardButton.No, True),
    ],
)
@pytest.mark.parametrize(
    ("language", "expected_title", "expected_notice"),
    [
        (
            "en",
            "Unresolved workflow request",
            "Closing this dialog does not cancel the request sent to the server. "
            "Any job it started may continue. Check the workflow list before starting "
            "another run.",
        ),
        (
            "ja-JP",
            "未解決のワークフロー要求",
            "このダイアログを閉じても、サーバーへ送信済みの要求は取り消されません。"
            "開始済みのジョブが続行することがあります。新しい実行を始める前に"
            "ワークフロー一覧を確認してください。",
        ),
    ],
)
def test_start_workflow_dialog_confirms_close_when_result_is_unknown(
    close_via: str,
    answer: QMessageBox.StandardButton,
    expected_visible: bool,
    language: str,
    expected_title: str,
    expected_notice: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _app()
    settings = QSettings(str(tmp_path / f"{language}.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", language)
    initialize_language(settings)
    yaml_file = tmp_path / "pending.yaml"
    yaml_file.write_text("name: pending\n", encoding="utf-8")
    dialog = StartWorkflowDialog()
    sent: list[tuple[str, dict[str, object]]] = []
    dialog.submitted.connect(lambda request_id, payload: sent.append((request_id, payload)))
    dialog.yaml_path_edit.setText(str(yaml_file))
    dialog.workspace_path_edit.setText(str(tmp_path))
    dialog.show()
    dialog.submit_button.click()
    request_id, payload = sent[0]
    dialog.show_request_failure("timeout", outcome_unknown=True, retry_allowed=True)

    assert dialog.cancel_button.isEnabled()
    assert dialog.yaml_path_edit.text() == str(yaml_file)
    assert dialog.workspace_path_edit.text() == str(tmp_path)
    assert dialog._request_id == request_id
    assert dialog._payload == payload

    questions: list[tuple[object, ...]] = []

    def answer_question(*args: object, **_kwargs: object) -> QMessageBox.StandardButton:
        questions.append(args)
        return answer

    monkeypatch.setattr(QMessageBox, "question", answer_question)
    if close_via == "button":
        dialog.cancel_button.click()
    else:
        dialog.close()

    assert len(questions) == 1
    assert questions[0][1] == expected_title
    assert questions[0][2] == expected_notice
    assert questions[0][3] == QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    assert questions[0][4] == QMessageBox.StandardButton.No
    assert dialog.isVisible() is expected_visible
    assert len(sent) == 1
    if expected_visible:
        assert dialog.yaml_path_edit.text() == str(yaml_file)
        assert dialog.workspace_path_edit.text() == str(tmp_path)
        assert dialog._request_id == request_id
        assert dialog._payload == payload


def test_start_workflow_dialog_rejects_oversized_invalid_utf8_and_bad_paths(tmp_path: Path) -> None:
    _app()
    dialog = StartWorkflowDialog()
    good_file = tmp_path / "valid.yml"
    good_file.write_text("name: valid\n", encoding="utf-8")
    oversized_file = tmp_path / "large.yaml"
    oversized_file.write_bytes(b"x" * (64 * 1024 + 1))
    invalid_utf8_file = tmp_path / "invalid.yaml"
    invalid_utf8_file.write_bytes(b"\xff")

    dialog.yaml_path_edit.setText(str(oversized_file))
    dialog.workspace_path_edit.setText(str(tmp_path))
    assert not dialog.submit_button.isEnabled()
    assert "64 KiB" in dialog.error_label.text()

    dialog.yaml_path_edit.setText(str(invalid_utf8_file))
    assert not dialog.submit_button.isEnabled()
    assert "UTF-8" in dialog.error_label.text()

    dialog.yaml_path_edit.setText(str(good_file))
    dialog.workspace_path_edit.setText(str(tmp_path / "missing"))
    assert not dialog.submit_button.isEnabled()
    assert any(
        text in dialog.preview_label.text().lower()
        for text in ("existing workspace", "作業フォルダー")
    )


def test_workflow_status_and_error_messages_are_known_and_translatable() -> None:
    _app()

    assert any(
        text in workflow_status_label("needs_reconciliation").lower()
        for text in ("status check required", "要状態確認")
    )
    assert any(text in workflow_status_label("unexpected").lower() for text in ("unknown", "不明"))
    assert any(
        text in workflow_error_message("forbidden").lower()
        for text in ("not authorized", "認証されません")
    )
    assert any(
        text in workflow_error_message("untrusted raw body").lower()
        for text in ("request failed", "要求に失敗")
    )


@pytest.mark.parametrize(
    ("language", "expected_title", "expected_reconciliation"),
    [
        ("en", "Workflow management", "Status check required"),
        ("ja-JP", "ワークフロー管理", "要状態確認"),
    ],
)
def test_workflow_dialog_translations(
    language: str, expected_title: str, expected_reconciliation: str, tmp_path: Path
) -> None:
    _app()
    settings = QSettings(str(tmp_path / f"{language}.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", language)
    initialize_language(settings)
    dialog = WorkflowManagementDialog()
    start_dialog = StartWorkflowDialog()

    assert dialog.windowTitle() == expected_title
    assert workflow_status_label("needs_reconciliation") == expected_reconciliation
    assert dialog.refresh_button.text() in {"Update", "更新"}
    assert dialog.result_tabs.tabText(1) == (
        "実行グラフ" if language == "ja-JP" else "Execution graph"
    )
    assert dialog.jobs_group.title() in {"Codex jobs", "Codexジョブ一覧"}
    assert start_dialog.job_count_combo.count() == 2
    assert start_dialog.job_count_notice.isHidden()
    start_dialog.job_count_combo.setCurrentIndex(start_dialog.job_count_combo.findData(2))
    assert not start_dialog.job_count_notice.isHidden()
    assert any(
        text in start_dialog.job_count_notice.text() for text in ("sequentially", "順次実行")
    )
