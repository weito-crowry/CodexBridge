from __future__ import annotations

from .i18n import tr


def workflow_definition_error_message(code: str) -> str:
    key = {
        "forbidden": "Saved definition request was not authorized",
        "not_found": "Saved definition was not found",
        "invalid": "Saved definition request is invalid",
        "mutation_conflict": "Saved definition mutation conflicts with an earlier request",
        "precondition_failed": "Saved definition changed on the server; reload it before saving",
        "precondition_required": "The current saved revision is required to create a new revision",
        "workflow_contract_invalid": "The workflow contract is invalid",
        "workflow_contract_required": "A workflow contract is required for this definition",
        "workflow_contract_unavailable": "Workflow contract storage is unavailable",
        "payload_too_large": "Saved definition request exceeded the size limit",
        "response_too_large": "Saved definition response exceeded the size limit",
        "request_too_large": "Saved definition request exceeded the size limit",
        "unapplied_graph_fragment": (
            "Apply or discard the property fragment before validating or saving"
        ),
        "timeout": "Saved definition request timed out",
        "network_error": "Saved definition connection failed",
        "invalid_json": "Saved definition response was invalid",
        "invalid_response": "Saved definition response was invalid",
        "http_error": "Saved definition request failed",
        "internal": "Saved definition request failed",
        "repository_unavailable": "Saved definition storage is unavailable",
        "invalid_source": "Workflow YAML is not valid UTF-8 text",
        "source_too_large": "Workflow YAML exceeds 64 KiB",
        "invalid_profile": "Maximum live Codex jobs must be between 1 and 3",
        "contract_required": "A workflow contract is required",
        "invalid_contract_json": "Workflow contract must be a JSON object",
        "invalid_request": "Saved definition request is invalid",
    }.get(code, "Saved definition request failed")
    return tr(key)


def saved_workflow_run_error_message(code: str) -> str:
    return tr(
        {
            "forbidden": "Saved workflow run was not authorized",
            "workflow_not_found": "Saved workflow definition was not found",
            "workflow_definition_not_found": "Saved workflow definition was not found",
            "not_found": "Saved workflow definition was not found",
            "workflow_input_invalid": "Workflow input does not match the saved contract",
            "workflow_capacity_reached": "Workflow capacity is reached",
            "workflow_resource_limit": "Workflow input exceeds the server resource limit",
            "payload_too_large": "Saved run request exceeded the size limit",
            "request_id_conflict": "Saved run request ID conflicts with an earlier request",
            "debug_invalid": "Saved workflow debug options are invalid",
            "debug_unsupported": "This saved workflow run does not support debug controls",
            "workflow_needs_reconciliation": "Saved run result is unknown and needs reconciliation",
            "workflow_worker_not_ready": (
                "Saved run result is unknown because worker startup failed"
            ),
            "workflow_service_unavailable": (
                "Saved run result may be unknown because the service is unavailable"
            ),
            "workflow_contract_unavailable": (
                "Saved run result may be unknown because the contract service is unavailable"
            ),
            "bridge_not_ready": "Saved run result may be unknown because Bridge was not ready",
            "invalid_workflow_request": "Saved workflow run request is invalid",
            "invalid": "Saved workflow run request is invalid",
            "workflow_not_authorized": "Saved workflow run was not authorized",
            "timeout": "Saved run result is unknown after a timeout",
            "network_error": "Saved run result is unknown after a connection failure",
            "invalid_json": "Saved run response was invalid; the run may have started",
            "invalid_response": "Saved run response was invalid; the run may have started",
            "response_too_large": (
                "Saved run response exceeded the size limit; the run may have started"
            ),
            "request_too_large": "Saved run request exceeded the size limit",
            "invalid_request": "Saved run request is invalid",
            "http_error": "Saved run result may be unknown after a server error",
        }.get(code, "Saved workflow run request failed")
    )
