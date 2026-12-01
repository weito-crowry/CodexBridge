from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows import interpreter
from codex_bridge.workflows.contracts import DRAFT_2020_12
from codex_bridge.workflows.interpreter import OwsError, validate_official_schema, validate_workflow


@pytest.fixture(autouse=True)
def clear_official_schema_cache():
    cached = getattr(interpreter, "_validate_official_schema_cached", None)
    if cached is not None:
        cached.cache_clear()
    yield
    if cached is not None:
        cached.cache_clear()


def _write_schema(path: Path, schema: dict[str, Any]) -> None:
    path.write_text(json.dumps(schema), encoding="utf-8")


def _schema(**properties: Any) -> dict[str, Any]:
    return {"$schema": DRAFT_2020_12, **properties}


def test_success_is_reused_only_for_same_definition_content(tmp_path: Path) -> None:
    schema_path = tmp_path / "schema.yaml"
    _write_schema(
        schema_path,
        _schema(
            type="object",
            properties={"value": {"type": "integer", "minimum": 0}},
            additionalProperties=False,
        ),
    )

    validate_official_schema({"value": 1}, schema_path=schema_path)
    validate_official_schema({"value": 1}, schema_path=schema_path)

    cache = interpreter._validate_official_schema_cached
    assert cache.cache_info().hits == 1
    assert cache.cache_info().misses == 1

    with pytest.raises(OwsError) as changed_definition_error:
        validate_official_schema({"value": -1}, schema_path=schema_path)
    assert "official OWS v1.0.3 schema violation at /value:" in str(changed_definition_error.value)

    with pytest.raises(OwsError) as repeated_invalid_error:
        validate_official_schema({"value": -1}, schema_path=schema_path)
    assert str(repeated_invalid_error.value) == str(changed_definition_error.value)
    assert cache.cache_info().misses == 3
    assert cache.cache_info().currsize == 1


def test_schema_file_content_is_reread_and_missing_file_is_detected(tmp_path: Path) -> None:
    schema_path = tmp_path / "custom-schema.yaml"
    definition = {"value": 1}
    _write_schema(schema_path, _schema(type="object"))
    validate_official_schema(definition, schema_path=schema_path)

    _write_schema(schema_path, _schema(type="array"))
    with pytest.raises(OwsError, match="official OWS v1.0.3 schema violation at /"):
        validate_official_schema(definition, schema_path=schema_path)

    cache = interpreter._validate_official_schema_cached
    assert cache.cache_info().misses == 2
    assert cache.cache_info().currsize == 1

    schema_path.unlink()
    with pytest.raises(OwsError, match="could not load official OWS v1.0.3 schema:"):
        validate_official_schema(definition, schema_path=schema_path)
    assert cache.cache_info().hits == 0


def test_cache_key_distinguishes_json_types_and_skips_non_json_values() -> None:
    cache_text = interpreter._official_schema_cache_definition_json

    assert cache_text(True) == "true"
    assert cache_text(1) == "1"
    assert cache_text(None) == "null"
    assert cache_text({"value": True}) != cache_text({"value": 1})
    assert cache_text({"value": 1}) == cache_text({"value": 1})
    assert cache_text({1: "non-string key"}) is None
    assert cache_text({"value": (1, 2)}) is None
    assert cache_text({"value": math.nan}) is None
    assert cache_text({"value": math.inf}) is None

    recursive: list[Any] = []
    recursive.append(recursive)
    assert cache_text(recursive) is None


def test_cache_is_bounded(tmp_path: Path) -> None:
    schema_path = tmp_path / "schema.yaml"
    _write_schema(schema_path, _schema(type="object"))

    for value in range(17):
        validate_official_schema({"value": value}, schema_path=schema_path)

    cache = interpreter._validate_official_schema_cached
    assert cache.cache_info().maxsize == 16
    assert cache.cache_info().currsize == 16
    misses = cache.cache_info().misses

    validate_official_schema({"value": 0}, schema_path=schema_path)
    assert cache.cache_info().misses == misses + 1


def test_non_d5_workflow_validation_uses_the_same_content_cache(tmp_path: Path) -> None:
    schema_path = tmp_path / "schema.yaml"
    _write_schema(schema_path, _schema(type="object"))
    definition = {
        "document": {
            "dsl": "1.0.3",
            "namespace": "codexbridge",
            "name": "legacy-cache-test",
            "version": "1.0.0",
        },
        "evaluate": {"language": "jq", "mode": "strict"},
        "do": [
            {
                "calculate": {
                    "call": "codex-job",
                    "with": {"prompt": "2+2を計算し、結果だけを返すこと"},
                }
            }
        ],
    }

    validate_workflow(definition, schema_path=schema_path, codex_job_live=True)
    validate_workflow(definition, schema_path=schema_path, codex_job_live=True)

    cache = interpreter._validate_official_schema_cached
    assert cache.cache_info().hits == 1
    assert cache.cache_info().misses == 1
