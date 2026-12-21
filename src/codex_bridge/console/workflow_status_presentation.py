from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QWidget

from .appearance import system_appearance_theme
from .i18n import tr

WorkflowStatusState = Literal[
    "success",
    "business_failure",
    "abnormal_termination",
    "status_check_required",
    "interrupted",
    "in_progress",
    "unverified",
    "unknown",
]


@dataclass(frozen=True, slots=True)
class WorkflowRunStatusPresentation:
    state: WorkflowStatusState
    label: str
    tooltip: str
    color_token: Literal["link", "error", "warning", "muted"]


_BUSINESS_FAILURES = frozenset({"BLOCKED", "FAILED", "FAIL", "INTERRUPTED", "REJECTED"})
_BUSINESS_SUCCESSES = frozenset({"ACCEPTED", "COMPLETED", "PASS", "READY_FOR_REVIEW", "SUCCEEDED"})
_KNOWN_BUSINESS_STATUSES = (
    _BUSINESS_FAILURES
    | _BUSINESS_SUCCESSES
    | frozenset({"IN_PROGRESS", "NOT_PROMISING", "TIMED_OUT", "UNKNOWN"})
)
_LIFECYCLE_LABELS = {
    "queued": "Workflow status: queued",
    "starting": "Workflow status: starting",
    "running": "Workflow status: running",
}
_KNOWN_LIFECYCLE_STATUSES = frozenset(
    {
        "queued",
        "starting",
        "running",
        "succeeded",
        "failed",
        "failed_to_start",
        "needs_reconciliation",
        "unknown",
        "interrupted",
        "cancelled",
        "canceled",
        "stopped",
    }
)


def workflow_run_status_presentation(
    status: object,
    business_status: object = None,
    *,
    verified: bool = True,
) -> WorkflowRunStatusPresentation:
    lifecycle = status.strip().lower() if isinstance(status, str) else None
    business = business_status.strip().upper() if isinstance(business_status, str) else None
    if verified is False:
        return _presentation("unverified", "Status not verified", "muted")
    if lifecycle in {"failed", "failed_to_start"}:
        return _presentation("abnormal_termination", "Abnormal termination", "error", lifecycle)
    if lifecycle == "needs_reconciliation":
        return _presentation("status_check_required", "Status check required", "warning", lifecycle)
    if lifecycle in {"interrupted", "cancelled", "canceled", "stopped"}:
        return _presentation("interrupted", "Interrupted", "muted", lifecycle)
    if lifecycle == "succeeded":
        if business in _BUSINESS_FAILURES:
            return _presentation(
                "business_failure", "Business failed", "error", lifecycle, business
            )
        if business in _BUSINESS_SUCCESSES:
            return _presentation("success", "Success", "link", lifecycle, business)
        if business is None:
            return _presentation(
                "success",
                "Workflow completed (business status not set)",
                "link",
                lifecycle,
                business_status_not_set=True,
            )
        return _presentation("unverified", "Status not verified", "muted", lifecycle, business)
    if lifecycle in _LIFECYCLE_LABELS:
        return _presentation(
            "in_progress", _LIFECYCLE_LABELS[lifecycle], "link", lifecycle, business
        )
    if lifecycle == "unknown" or lifecycle not in _KNOWN_LIFECYCLE_STATUSES:
        return _presentation("unknown", "Unknown", "muted", lifecycle, business)
    return _presentation("unknown", "Unknown", "muted", lifecycle, business)


def workflow_status_color(
    presentation: WorkflowRunStatusPresentation,
    widget: QWidget,
) -> QColor:
    appearance = getattr(widget.window(), "_appearance_controller", None)
    theme = getattr(appearance, "theme", None)
    tokens = getattr(theme, "tokens", None)
    if tokens is None:
        tokens = system_appearance_theme().tokens
    token_name = {
        "link": "link",
        "error": "error",
        "warning": "warning",
        "muted": "muted_text",
    }[presentation.color_token]
    color = getattr(tokens, token_name)
    return QColor(color)


def apply_workflow_status_label(
    widget: QWidget,
    presentation: WorkflowRunStatusPresentation,
) -> None:
    palette = widget.palette()
    palette.setColor(widget.foregroundRole(), workflow_status_color(presentation, widget))
    widget.setPalette(palette)
    widget.setProperty("workflowStatusState", presentation.state)


def _presentation(
    state: WorkflowStatusState,
    label: str,
    color_token: Literal["link", "error", "warning", "muted"],
    lifecycle: str | None = None,
    business: str | None = None,
    *,
    business_status_not_set: bool = False,
) -> WorkflowRunStatusPresentation:
    translated_label = tr(label)
    details = [translated_label]
    if lifecycle in _KNOWN_LIFECYCLE_STATUSES:
        details.append(tr("Workflow lifecycle: {p0}", p0=tr(lifecycle)))
    if business in _KNOWN_BUSINESS_STATUSES:
        details.append(tr("Business outcome: {p0}", p0=tr(business)))
    elif business_status_not_set:
        details.append(tr("Business status: not set"))
    return WorkflowRunStatusPresentation(
        state=state,
        label=translated_label,
        tooltip="\n".join(details),
        color_token=color_token,
    )
