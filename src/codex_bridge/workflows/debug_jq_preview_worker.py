"""Isolated stdin/stdout worker for the internal jq preview service."""

from __future__ import annotations

import json
import math
import sys
from typing import Any

_MAX_RESULTS = 100
_MAX_RESULT_BYTES = 262_144


def _error(code: str) -> None:
    _send({"status": "error", "error_code": code})


def _send(value: dict[str, Any]) -> None:
    try:
        output = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        sys.stdout.buffer.write(output.encode("utf-8"))
    except Exception:
        return


def _check_output(outputs: list[Any]) -> bool:
    nodes = 0

    def visit(value: Any, depth: int) -> bool:
        nonlocal nodes
        nodes += 1
        if nodes > 10_000 or depth > 32:
            return False
        if value is None or type(value) in (bool, int):
            return True
        if type(value) is float:
            return math.isfinite(value)
        if type(value) is str:
            return len(value) <= 65_536
        if type(value) is list:
            return len(value) <= 1_000 and all(visit(child, depth + 1) for child in value)
        if type(value) is dict:
            return len(value) <= 1_000 and all(
                type(key) is str and visit(child, depth + 1) for key, child in value.items()
            )
        return False

    return (
        type(outputs) is list
        and len(outputs) <= _MAX_RESULTS
        and visit(outputs, 0)
        and len(json.dumps(outputs, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        <= _MAX_RESULT_BYTES
    )


def main() -> int:
    try:
        request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if type(request) is not dict:
            _error("evaluation_failed")
            return 0
        expression = request["expression"]
        data = request["data"]
        variables = request["variables"]
        if type(expression) is not str or type(variables) is not dict:
            _error("evaluation_failed")
            return 0
        import jq

        try:
            program = jq.compile(f"limit({_MAX_RESULTS + 1}; (\n{expression}\n))", args=variables)
        except Exception:
            _error("syntax_error")
            return 0
        try:
            outputs = program.input_value(data).all()
        except Exception:
            _error("evaluation_error")
            return 0
        if type(outputs) is not list or len(outputs) > _MAX_RESULTS:
            _error("output_limit_exceeded")
            return 0
        try:
            bounded = _check_output(outputs)
        except Exception:
            bounded = False
        if not bounded:
            _error("output_limit_exceeded")
            return 0
        _send({"status": "ok", "outputs": outputs})
        return 0
    except Exception:
        _error("evaluation_failed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
