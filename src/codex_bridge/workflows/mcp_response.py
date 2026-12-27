"""Size accounting for Workflow MCP responses."""

from __future__ import annotations

import json
from typing import Any

from mcp.types import CallToolResult, TextContent
from pydantic_core import to_json

MAX_MCP_RESPONSE_BYTES = 64 * 1024
# Leave room for JSON-RPC framing, the request ID and SSE framing.
_MCP_FRAMING_BYTES = 256


def compact_response_size(response: dict[str, Any]) -> int:
    return len(
        json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )


def structured_response_size(response: dict[str, Any]) -> int:
    """Budget both copies of a dict returned by MCPServer's tool converter."""
    result = CallToolResult(
        structured_content=response,
        content=[TextContent(type="text", text=to_json(response, indent=2).decode("utf-8"))],
    )
    return len(result.model_dump_json(by_alias=True).encode("utf-8")) + _MCP_FRAMING_BYTES
