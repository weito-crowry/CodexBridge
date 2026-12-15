from __future__ import annotations

from .i18n import tr


def workflow_error_message(code: str) -> str:
    key = {
        "forbidden": "Workflow request was not authorized",
        "workflow_not_found": "Workflow was not found",
        "workflow_needs_reconciliation": "Workflow needs reconciliation",
        "workflow_failed_to_start": "Workflow failed to start",
        "workflow_failed": "Workflow failed",
        "workflow_state_unknown": "Workflow state is unknown",
        "workflow_capacity_reached": "Workflow capacity is reached",
        "workflow_worker_not_ready": "Workflow worker is not ready",
        "workflow_service_unavailable": "Workflow service is unavailable",
        "bridge_not_ready": "Bridge is not ready",
        "invalid_workflow_request": "Workflow request is invalid",
        "request_id_conflict": "Request ID conflicts with an existing workflow",
        "timeout": "Workflow request timed out",
        "network_error": "Workflow connection failed",
        "invalid_json": "Workflow response was invalid",
        "invalid_response": "Workflow response was invalid",
        "response_too_large": "Workflow response exceeded the size limit",
        "request_too_large": "Workflow request exceeded the size limit",
        "http_error": "Workflow request failed",
        "invalid_request": "Workflow request is invalid",
        "workflow_in_progress": "Workflow is still running",
        "failed": "Workflow status: failed",
        "failed_to_start": "Workflow status: failed to start",
        "needs_reconciliation": "Workflow status: needs reconciliation",
        "unknown": "Workflow status: unknown",
    }.get(code, "Workflow request failed")
    return tr(key)
