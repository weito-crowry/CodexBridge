from __future__ import annotations

import argparse
import cProfile
import hashlib
import importlib
import importlib.util
import json
import math
import pstats
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

_SQL_BOOK: TimerBook | None = None


class TimerBook:
    def __init__(self) -> None:
        self.enabled = True
        self._samples: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
        self._lock = threading.Lock()

    def measure(self, name: str, operation: Callable[[], Any]) -> Any:
        if not self.enabled:
            return operation()
        wall_start = time.perf_counter_ns()
        process_start = time.process_time_ns()
        thread_start = time.thread_time_ns()
        try:
            return operation()
        finally:
            self.record(
                name,
                time.perf_counter_ns() - wall_start,
                time.process_time_ns() - process_start,
                time.thread_time_ns() - thread_start,
            )

    def record(self, name: str, wall_ns: int, process_ns: int, thread_ns: int) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._samples[name].append((wall_ns, process_ns, thread_ns))

    def clear(self) -> None:
        with self._lock:
            self._samples.clear()

    def summaries(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [(name, list(values)) for name, values in self._samples.items()]
        rows: list[dict[str, Any]] = []
        for name, values in items:
            walls = sorted(value[0] / 1_000_000 for value in values)
            processes = [value[1] / 1_000_000 for value in values]
            threads = [value[2] / 1_000_000 for value in values]
            rows.append(
                {
                    "name": name,
                    "count": len(values),
                    "wall_total_ms": round(sum(walls), 3),
                    "wall_median_ms": round(statistics.median(walls), 3),
                    "wall_p90_ms": round(_percentile(walls, 0.90), 3),
                    "wall_max_ms": round(max(walls), 3),
                    "process_cpu_total_ms": round(sum(processes), 3),
                    "thread_cpu_total_ms": round(sum(threads), 3),
                }
            )
        return sorted(rows, key=lambda row: row["wall_total_ms"], reverse=True)


def _percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    return values[max(0, math.ceil(quantile * len(values)) - 1)]


class _ProfiledCursor(sqlite3.Cursor):
    def _measured(self, operation: str, sql: str, parameters: Any = ()) -> Any:
        book = _SQL_BOOK
        if book is None or not book.enabled:
            if operation == "execute":
                return super().execute(sql, parameters)
            if operation == "executemany":
                return super().executemany(sql, parameters)
            return super().executescript(sql)

        token = sql.lstrip().split(None, 1)
        kind = token[0].upper() if token else "EMPTY"
        label = f"sqlite.{operation}.{kind}"
        if operation == "execute":
            return book.measure(
                label, lambda: super(_ProfiledCursor, self).execute(sql, parameters)
            )
        if operation == "executemany":
            return book.measure(
                label, lambda: super(_ProfiledCursor, self).executemany(sql, parameters)
            )
        return book.measure(label, lambda: super(_ProfiledCursor, self).executescript(sql))

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        return self._measured("execute", sql, parameters)

    def executemany(self, sql: str, parameters: Any) -> sqlite3.Cursor:
        return self._measured("executemany", sql, parameters)

    def executescript(self, sql: str) -> sqlite3.Cursor:
        return self._measured("executescript", sql)

    def fetchone(self) -> Any:
        book = _SQL_BOOK
        if book is None or not book.enabled:
            return super().fetchone()
        return book.measure("sqlite.fetchone", lambda: super(_ProfiledCursor, self).fetchone())

    def fetchall(self) -> list[Any]:
        book = _SQL_BOOK
        if book is None or not book.enabled:
            return super().fetchall()
        return book.measure("sqlite.fetchall", lambda: super(_ProfiledCursor, self).fetchall())

    def fetchmany(self, size: int | None = None) -> list[Any]:
        book = _SQL_BOOK
        if book is None or not book.enabled:
            return super().fetchmany() if size is None else super().fetchmany(size)
        if size is None:
            return book.measure(
                "sqlite.fetchmany", lambda: super(_ProfiledCursor, self).fetchmany()
            )
        return book.measure(
            "sqlite.fetchmany", lambda: super(_ProfiledCursor, self).fetchmany(size)
        )


class _ProfiledConnection(sqlite3.Connection):
    def cursor(self, factory: Any = None) -> sqlite3.Cursor:
        return super().cursor(factory or _ProfiledCursor)

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any) -> sqlite3.Cursor:
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql: str) -> sqlite3.Cursor:
        return self.cursor().executescript(sql)

    def commit(self) -> None:
        book = _SQL_BOOK
        if book is None or not book.enabled:
            return super().commit()
        return book.measure("sqlite.commit", super().commit)

    def rollback(self) -> None:
        book = _SQL_BOOK
        if book is None or not book.enabled:
            return super().rollback()
        return book.measure("sqlite.rollback", super().rollback)

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool | None:
        book = _SQL_BOOK
        if book is None or not book.enabled:
            return super().__exit__(exc_type, exc, traceback)
        return book.measure(
            "sqlite.context_exit",
            lambda: super(_ProfiledConnection, self).__exit__(exc_type, exc, traceback),
        )


@contextmanager
def _instrument(
    book: TimerBook,
    *,
    close_connections_on_exit: bool = True,
) -> Iterator[None]:
    global _SQL_BOOK
    from codex_bridge.workflows import (
        agent_runtime,
        contracts,
        definition_contract,
        interpreter,
        strict_binding,
        strict_definitions,
        strict_executor,
        strict_manifest,
        strict_reader_gate,
        strict_variable_logic,
        strict_variable_mutations,
        strict_variable_runtime,
        structured_loops,
    )
    from codex_bridge.workflows import definitions as workflow_definitions

    restore: list[Callable[[], None]] = []
    profiled_connections: list[sqlite3.Connection] = []

    def patch_function(owner: Any, attribute: str, label: str) -> None:
        original = getattr(owner, attribute)

        @wraps(original)
        def measured(*args: Any, **kwargs: Any) -> Any:
            return book.measure(label, lambda: original(*args, **kwargs))

        setattr(owner, attribute, measured)
        restore.append(lambda: setattr(owner, attribute, original))

    def patch_method(owner: type[Any], attribute: str, label: str) -> None:
        original = owner.__dict__[attribute]

        @wraps(original)
        def measured(instance: Any, *args: Any, **kwargs: Any) -> Any:
            return book.measure(label, lambda: original(instance, *args, **kwargs))

        setattr(owner, attribute, measured)
        restore.append(lambda: setattr(owner, attribute, original))

    def patch_classmethod(owner: type[Any], attribute: str, label: str) -> None:
        original_descriptor = owner.__dict__[attribute]
        original = original_descriptor.__func__

        @wraps(original)
        def measured(cls: type[Any], *args: Any, **kwargs: Any) -> Any:
            return book.measure(label, lambda: original(cls, *args, **kwargs))

        setattr(owner, attribute, classmethod(measured))
        restore.append(lambda: setattr(owner, attribute, original_descriptor))

    try:
        patch_function(interpreter, "validate_workflow", "validate_workflow")
        patch_function(
            workflow_definitions,
            "validate_workflow",
            "definitions.validate_workflow",
        )
        patch_function(interpreter, "validate_official_schema", "validate_official_schema")
        patch_function(
            structured_loops, "compile_structured_loop_plan", "compile_structured_loop_plan"
        )
        patch_function(
            structured_loops,
            "_compile_structured_loop_plan",
            "_compile_structured_loop_plan",
        )
        patch_function(
            interpreter,
            "compile_static_jq_expression",
            "interpreter.compile_static_jq_expression",
        )
        patch_function(
            structured_loops,
            "compile_static_jq_expression",
            "structured_loops.compile_static_jq_expression",
        )
        patch_function(interpreter.jq, "compile", "jq.compile")
        patch_function(contracts, "compile_contract", "compile_contract")
        patch_function(
            contracts,
            "_compile_contract_from_canonical",
            "contracts._compile_contract_from_canonical",
        )
        patch_function(
            strict_definitions,
            "compile_contract",
            "strict_definitions.compile_contract",
        )
        patch_function(
            structured_loops,
            "compile_contract",
            "structured_loops.compile_contract",
        )
        patch_function(
            strict_variable_logic,
            "compile_contract",
            "strict_variable_logic.compile_contract",
        )
        patch_function(
            strict_variable_logic,
            "resolve_variable_declarations",
            "strict_variable_logic.resolve_variable_declarations",
        )
        patch_function(
            strict_variable_logic,
            "_resolve_variable_declarations_uncached",
            "strict_variable_logic._resolve_variable_declarations_uncached",
        )
        patch_function(
            strict_variable_mutations,
            "resolve_variable_declarations",
            "strict_variable_mutations.resolve_variable_declarations",
        )
        patch_function(
            strict_variable_runtime,
            "resolve_variable_declarations",
            "strict_variable_runtime.resolve_variable_declarations",
        )
        patch_function(
            definition_contract, "compile_definition_contract", "compile_definition_contract"
        )
        patch_function(contracts, "normalize_input", "contracts.normalize_input")
        patch_function(strict_binding, "normalize_input", "strict_binding.normalize_input")
        patch_function(json, "loads", "json.loads")
        patch_function(json, "dumps", "json.dumps")
        patch_function(importlib.import_module("yaml"), "safe_load", "yaml.safe_load")
        patch_function(hashlib, "sha256", "hashlib.sha256")

        patch_function(strict_executor, "_verified_d5_adapter", "_verified_d5_adapter")
        patch_function(strict_executor, "_d5_checkpoint_body", "_d5_checkpoint_body")
        patch_classmethod(
            strict_variable_runtime.StrictWorkflowVariableRuntimeAdapter,
            "from_manifest_claim",
            "from_manifest_claim",
        )
        patch_classmethod(
            strict_variable_runtime.StrictWorkflowVariableRuntimeAdapter,
            "_from_reserved_manifest_bytes",
            "_from_reserved_manifest_bytes",
        )
        patch_method(
            strict_variable_runtime.StrictWorkflowVariableRuntimeAdapter,
            "__init__",
            "StrictWorkflowVariableRuntimeAdapter.__init__",
        )
        patch_function(strict_reader_gate, "classify_readonly", "classify_readonly")
        patch_function(
            strict_reader_gate,
            "verify_strict_reserved_readonly",
            "verify_strict_reserved_readonly",
        )
        patch_function(
            strict_variable_runtime,
            "verify_strict_reserved_readonly",
            "strict_variable_runtime.verify_strict_reserved_readonly",
        )
        patch_method(
            strict_manifest.StrictWorkflowSnapshotVerifier,
            "verify_reserved",
            "StrictWorkflowSnapshotVerifier.verify_reserved",
        )
        patch_function(strict_manifest, "_verify_snapshot_files", "_verify_snapshot_files")
        patch_method(
            strict_definitions.StrictWorkflowDefinitionStore,
            "get",
            "DefinitionStore.get",
        )
        patch_method(
            strict_definitions.StrictWorkflowDefinitionStore,
            "_get_strict_revision_with_identity",
            "DefinitionStore.get_strict_revision_with_identity",
        )
        patch_method(
            strict_definitions.StrictWorkflowDefinitionStore,
            "_read_strict_revision_raw_identity",
            "DefinitionStore.read_strict_revision_raw_identity",
        )
        patch_method(
            strict_definitions.StrictWorkflowDefinitionStore,
            "_read_exact_revision_rows",
            "DefinitionStore.read_exact_revision_rows",
        )
        patch_method(
            strict_definitions.StrictWorkflowDefinitionStore,
            "_revision_from_row",
            "StrictDefinitionStore._revision_from_row",
        )
        patch_method(
            workflow_definitions.WorkflowDefinitionRepository,
            "_revision_from_row",
            "WorkflowDefinitionRepository._revision_from_row",
        )
        patch_method(
            strict_binding.StrictWorkflowBindingVerifier,
            "verify_normalized_input",
            "BindingVerifier.verify_normalized_input",
        )
        patch_method(
            strict_variable_mutations.StrictWorkflowVariableMutationStore,
            "__init__",
            "MutationStore.construct",
        )
        patch_method(
            strict_variable_mutations.StrictWorkflowVariableMutationStore,
            "inspect_ledger",
            "MutationStore.inspect_ledger",
        )
        patch_function(
            strict_manifest,
            "_inspect_initial_variable_store",
            "initial_variable_store.inspect",
        )
        patch_function(
            agent_runtime,
            "inspect_agent_ledger_binding",
            "agent_ledger.inspect_binding",
        )

        original_connect = sqlite3.connect

        @wraps(original_connect)
        def profiled_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            if len(args) < 6 and "factory" not in kwargs:
                kwargs["factory"] = _ProfiledConnection
            connection = book.measure(
                "sqlite.connect",
                lambda: original_connect(*args, **kwargs),
            )
            profiled_connections.append(connection)
            return connection

        sqlite3.connect = profiled_connect  # type: ignore[assignment]
        _SQL_BOOK = book
        restore.append(lambda: setattr(sqlite3, "connect", original_connect))
        yield
    finally:
        for undo in reversed(restore):
            undo()
        _SQL_BOOK = None
        if close_connections_on_exit:
            for connection in profiled_connections:
                try:
                    connection.close()
                except Exception:
                    pass


def _read_i5_recipe() -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    from codex_bridge.workflows.interpreter import parse_workflow_text

    recipe = ROOT / "docs/workflow-design/phases/d5-i5-repair-loop-recipe"
    source = (recipe / "definition.yaml").read_text(encoding="utf-8")
    definition = parse_workflow_text(source)
    contract = json.loads((recipe / "contract.json").read_text(encoding="utf-8"))
    input_data = json.loads((recipe / "input.example.json").read_text(encoding="utf-8"))
    return source, definition, contract, input_data


def _make_i5_reserved_run(
    parent: Path,
    source: str,
    definition: dict[str, Any],
    contract_value: dict[str, Any],
    input_data: dict[str, Any],
) -> tuple[Path, str, tuple[str, ...], Any]:
    from codex_bridge.workflows.agent_ledger import AgentInvocationLedger
    from codex_bridge.workflows.agent_runtime import canonical_agent_target_context
    from codex_bridge.workflows.definition_contract import compile_definition_contract
    from codex_bridge.workflows.strict_binding import StrictWorkflowBindingVerifier
    from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
    from codex_bridge.workflows.strict_manifest import StrictWorkflowSnapshotWriter
    from codex_bridge.workflows.strict_reader_gate import _reserve_prepared_strict_run
    from codex_bridge.workflows.strict_requests import StrictWorkflowRequestStore
    from codex_bridge.workflows.strict_variable_runtime import checkpoint_identity_from_manifest
    from codex_bridge.workflows.strict_variables import (
        StrictWorkflowRunBindingInput,
        StrictWorkflowVariableStore,
    )
    from codex_bridge.workflows.structured_loops import compile_structured_loop_plan

    state_root = parent / "state"
    workspace = parent / "workspace"
    state_root.mkdir()
    workspace.mkdir()
    allowed_roots = (str(workspace.resolve()),)
    StrictWorkflowRequestStore(state_root).initialize_new_database()
    definitions = StrictWorkflowDefinitionStore(state_root)
    definitions.initialize_new_database()
    compiled_contract = compile_definition_contract(contract_value)
    plan = compile_structured_loop_plan(definition, strict_contract=compiled_contract)
    if not plan.is_d5_revision:
        raise RuntimeError("I5 fixture did not compile as a D5 revision")
    revision = definitions.create(
        mutation_request_id=f"issue232-profile-{uuid4().hex}",
        source_yaml=source,
        max_live_codex_jobs=1,
        contract=contract_value,
    )
    workflow_id = str(uuid4())
    run_id = f"run-{uuid4().hex}"
    normalization = StrictWorkflowBindingVerifier(state_root).normalize_for_definition(
        revision.definition_id,
        revision.revision,
        input_data,
    )
    run_directory = state_root / run_id
    run_directory.mkdir()
    created_at = datetime.now(UTC)
    binding = StrictWorkflowRunBindingInput(
        run_id=run_id,
        workflow_id=workflow_id,
        definition_id=revision.definition_id,
        definition_revision=revision.revision,
        contract_sha256=revision.contract_sha256,
        binding_digest=revision.binding_digest,
        normalized_input_sha256=normalization.normalized_input_sha256,
        created_at=created_at,
    )
    StrictWorkflowVariableStore(run_directory).initialize_new_database(binding)
    manifest = StrictWorkflowSnapshotWriter(state_root, allowed_roots).prepare_snapshot(
        workflow_id=workflow_id,
        run_id=run_id,
        definition_id=revision.definition_id,
        definition_revision=revision.revision,
        workspace_root=allowed_roots[0],
        normalized_input=normalization,
        created_at=created_at,
    )
    if plan.agent_calls:
        AgentInvocationLedger.initialize_new_database(
            run_directory,
            checkpoint_identity_from_manifest(manifest),
            canonical_agent_target_context(18001, allowed_roots[0]),
        )
    reserved = _reserve_prepared_strict_run(
        state_root,
        run_id,
        client_request_id=f"issue232-profile-{uuid4().hex}",
        allowed_roots=allowed_roots,
    )
    if reserved.verification.manifest != manifest:
        raise RuntimeError("isolated I5 reservation readback differed")
    return state_root, run_id, allowed_roots, plan


def _load_i3b_test_helpers() -> Any:
    path = ROOT / "tests/test_workflow_d5_i3b_durable_loop_execution.py"
    spec = importlib.util.spec_from_file_location("issue232_d5_i3b_helpers", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load the existing D5 fixture helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _checkpoint_arguments(
    state_root: Path,
    run_id: str,
    allowed_roots: tuple[str, ...],
    adapter: Any,
    plan: Any,
) -> tuple[Any, ...]:
    from codex_bridge.workflows.contracts import sha256_json
    from codex_bridge.workflows.strict_executor import (
        _d5_checkpoint_body,
        _d5_checkpoint_identity,
        _d5_plan_sha256,
    )

    outer_loop = next(item for item in plan.loops if not item.enclosing_loop_pointers)
    payload = {
        "phase": "entry",
        "node_id": outer_loop.node_pointer,
        "iteration_vector": [],
    }
    action_identity = _d5_checkpoint_identity("scoped_projection", payload)
    return (
        _d5_checkpoint_body,
        str(state_root),
        run_id,
        list(allowed_roots),
        adapter.checkpoint_identity,
        _d5_plan_sha256(adapter),
        "scoped_projection",
        action_identity,
        payload,
        sha256_json(payload),
    )


def _call_checkpoint(arguments: tuple[Any, ...]) -> Any:
    function, *args = arguments
    return function(*args)


def _schema_benchmark(
    book: TimerBook,
    definition: dict[str, Any],
    compiled_contract: Any,
) -> dict[str, Any]:
    from codex_bridge.workflows import interpreter

    cache = interpreter._validate_official_schema_cached
    cache.cache_clear()
    options = {"strict_contract": compiled_contract, "max_live_codex_jobs": 1}
    measurements: list[dict[str, Any]] = []
    with _instrument(book):
        for index in range(4):
            label = "cold" if index == 0 else "warm"
            started = time.perf_counter_ns()
            cpu_started = time.process_time_ns()
            interpreter.validate_workflow(definition, **options)
            measurements.append(
                {
                    "temperature": label,
                    "wall_ms": round((time.perf_counter_ns() - started) / 1_000_000, 3),
                    "process_cpu_ms": round((time.process_time_ns() - cpu_started) / 1_000_000, 3),
                    "schema_cache": {
                        "hits": cache.cache_info().hits,
                        "misses": cache.cache_info().misses,
                        "size": cache.cache_info().currsize,
                    },
                }
            )
    nested = book.summaries()
    book.clear()
    return {"runs": measurements, "nested_calls": nested}


def _profile_one(label: str, operation: Callable[[], Any]) -> dict[str, Any]:
    profiler = cProfile.Profile(timer=time.thread_time_ns, timeunit=1e-9)
    wall_started = time.perf_counter_ns()
    profiler.enable()
    operation()
    profiler.disable()
    wall_ms = (time.perf_counter_ns() - wall_started) / 1_000_000
    stats = pstats.Stats(profiler).strip_dirs()
    functions = sorted(stats.stats.items(), key=lambda item: item[1][2], reverse=True)
    rows: list[dict[str, Any]] = []
    for function, data in functions:
        filename, line, name = function
        calls, _, self_cpu, cumulative_cpu, _ = data
        rows.append(
            {
                "function": f"{Path(filename).name}:{line}:{name}",
                "calls": calls,
                "self_cpu_ms": round(self_cpu * 1000, 3),
                "cumulative_cpu_ms": round(cumulative_cpu * 1000, 3),
            }
        )
        if len(rows) == 20:
            break
    return {"scope": label, "profiled_wall_ms": round(wall_ms, 3), "top_self_cpu": rows}


def _run_profile(args: argparse.Namespace) -> dict[str, Any]:
    from dataclasses import asdict

    from codex_bridge.workflows import (
        contracts,
        strict_variable_logic,
        structured_loops,
        workflow_compile_cache,
    )
    from codex_bridge.workflows.contracts import compile_contract, sha256_json
    from codex_bridge.workflows.strict_executor import _verified_d5_adapter
    from codex_bridge.workflows.strict_manifest import parse_strict_manifest_v2
    from codex_bridge.workflows.strict_variable_runtime import checkpoint_identity_from_manifest

    source, definition, contract, input_data = _read_i5_recipe()
    compiled_contract = compile_contract(contract)
    book = TimerBook()
    schema = _schema_benchmark(book, definition, compiled_contract)
    with tempfile.TemporaryDirectory(prefix="codexbridge-issue232-") as temp:
        state_root, run_id, allowed_roots, plan = _make_i5_reserved_run(
            Path(temp), source, definition, contract, input_data
        )
        manifest = parse_strict_manifest_v2((state_root / run_id / "manifest.json").read_bytes())
        identity = checkpoint_identity_from_manifest(manifest)

        def detached(value: Any) -> Any:
            if type(value) in (tuple, list):
                return [detached(item) for item in value]
            if type(value) is dict:
                return {key: detached(item) for key, item in value.items()}
            return value

        plan_sha256 = sha256_json(detached(asdict(plan)))
        arguments = {
            "state_root": str(state_root),
            "run_id": run_id,
            "allowed_roots": list(allowed_roots),
            "expected_identity": identity,
            "expected_plan_sha256": plan_sha256,
        }

        workflow_compile_cache._compile_static_jq_cached.cache_clear()
        structured_loops._compile_structured_loop_plan_cached.cache_clear()
        contracts._compile_contract_cached.cache_clear()
        strict_variable_logic._resolve_variable_declarations_cached.cache_clear()
        book.clear()
        with _instrument(book):
            adapter_samples: list[dict[str, Any]] = []
            adapters: list[Any] = []
            for index in range(4):
                label = "adapter_cold_first" if index == 0 else "adapter_warm"
                started = time.perf_counter_ns()
                process_started = time.process_time_ns()
                thread_started = time.thread_time_ns()
                current = _verified_d5_adapter(
                    arguments["state_root"],
                    arguments["run_id"],
                    arguments["allowed_roots"],
                    arguments["expected_identity"],
                    arguments["expected_plan_sha256"],
                )
                adapter_samples.append(
                    {
                        "temperature": label,
                        "wall_ms": round((time.perf_counter_ns() - started) / 1_000_000, 3),
                        "process_cpu_ms": round(
                            (time.process_time_ns() - process_started) / 1_000_000, 3
                        ),
                        "thread_cpu_ms": round(
                            (time.thread_time_ns() - thread_started) / 1_000_000, 3
                        ),
                    }
                )
                adapters.append(current)
            adapter_nested = book.summaries()
            adapter_cache_info = _workflow_compile_cache_info()
            book.clear()
            checkpoint_arguments = _checkpoint_arguments(
                state_root,
                run_id,
                allowed_roots,
                adapters[-1],
                plan,
            )
            checkpoint_runs: list[dict[str, Any]] = []
            checkpoint_result: Any = None
            for _ in range(3):
                started = time.perf_counter_ns()
                process_started = time.process_time_ns()
                thread_started = time.thread_time_ns()
                checkpoint_result = _call_checkpoint(checkpoint_arguments)
                checkpoint_runs.append(
                    {
                        "wall_ms": round((time.perf_counter_ns() - started) / 1_000_000, 3),
                        "process_cpu_ms": round(
                            (time.process_time_ns() - process_started) / 1_000_000, 3
                        ),
                        "thread_cpu_ms": round(
                            (time.thread_time_ns() - thread_started) / 1_000_000, 3
                        ),
                    }
                )
            checkpoint_nested = book.summaries()
            checkpoint_cache_info = _workflow_compile_cache_info()
        # Rebuild a clean function tuple after instrumented wrappers have been
        # restored so cProfile measures the original call path.
        checkpoint_arguments = _checkpoint_arguments(
            state_root,
            run_id,
            allowed_roots,
            adapters[-1],
            plan,
        )

        output: dict[str, Any] = {
            "python": sys.version.split()[0],
            "base_sha": _git_head(),
            "fixture": "D5-I5 saved recipe in isolated temporary strict state",
            "measurement_model": "perf_counter_ns, process_time_ns, thread_time_ns",
            "schema_validation": schema,
            "compile_cache": {
                "after_adapter_rebuilds": adapter_cache_info,
                "after_representative_checkpoint": checkpoint_cache_info,
            },
            "adapter": {
                "runs": adapter_samples,
                "nested_calls": adapter_nested,
            },
            "representative_checkpoint": {
                "action": "scoped_projection",
                "run_count": len(checkpoint_runs),
                "runs": checkpoint_runs,
                "result_type": type(checkpoint_result).__name__,
                "result_field_count": len(checkpoint_result)
                if type(checkpoint_result) is dict
                else None,
                "nested_calls": checkpoint_nested,
                "fake_dispatch_count": 0,
            },
            "limitations": [
                (
                    "adapter_cold_first is first measured rebuild after reservation; "
                    "OS cache is not flushed"
                ),
                "nested function wall totals overlap and must not be summed",
                "SQLite wrappers add small per-call instrumentation overhead",
            ],
        }
        if args.cprofile:
            output["cprofile"] = _profile_baseline(
                arguments,
                checkpoint_arguments,
                adapter_samples,
                checkpoint_runs,
            )
        return output


def _workflow_compile_cache_info() -> dict[str, dict[str, int | None]]:
    from codex_bridge.workflows import (
        contracts,
        strict_variable_logic,
        structured_loops,
        workflow_compile_cache,
    )

    static_jq = workflow_compile_cache._compile_static_jq_cached.cache_info()
    loop_plan = structured_loops._compile_structured_loop_plan_cached.cache_info()
    contract = contracts._compile_contract_cached.cache_info()
    declarations = strict_variable_logic._resolve_variable_declarations_cached.cache_info()
    return {
        "static_jq": {
            "hits": static_jq.hits,
            "misses": static_jq.misses,
            "maxsize": static_jq.maxsize,
            "currsize": static_jq.currsize,
        },
        "loop_plan": {
            "hits": loop_plan.hits,
            "misses": loop_plan.misses,
            "maxsize": loop_plan.maxsize,
            "currsize": loop_plan.currsize,
        },
        "contract": {
            "hits": contract.hits,
            "misses": contract.misses,
            "maxsize": contract.maxsize,
            "currsize": contract.currsize,
        },
        "variable_declarations": {
            "hits": declarations.hits,
            "misses": declarations.misses,
            "maxsize": declarations.maxsize,
            "currsize": declarations.currsize,
        },
    }


def _git_head() -> str:
    import subprocess

    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.strip()


def _profile_baseline(
    adapter_arguments: dict[str, Any],
    checkpoint_arguments: tuple[Any, ...],
    adapter_samples: list[dict[str, Any]],
    checkpoint_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    from codex_bridge.workflows.strict_executor import _verified_d5_adapter

    baseline_adapter = statistics.median(row["wall_ms"] for row in adapter_samples)
    baseline_checkpoint = statistics.median(row["wall_ms"] for row in checkpoint_runs)
    profile_adapter = _profile_one(
        "_verified_d5_adapter",
        lambda: _verified_d5_adapter(
            adapter_arguments["state_root"],
            adapter_arguments["run_id"],
            adapter_arguments["allowed_roots"],
            adapter_arguments["expected_identity"],
            adapter_arguments["expected_plan_sha256"],
        ),
    )
    profile_checkpoint = _profile_one(
        "_d5_checkpoint_body(scoped_projection)",
        lambda: _call_checkpoint(checkpoint_arguments),
    )
    return {
        "timer": "time.thread_time_ns with 1e-9 scaling; self and cumulative CPU milliseconds",
        "adapter_unprofiled_median_wall_ms": round(baseline_adapter, 3),
        "checkpoint_unprofiled_median_wall_ms": round(baseline_checkpoint, 3),
        "adapter": profile_adapter,
        "checkpoint": profile_checkpoint,
        "overhead_note": (
            "cProfile runs are separate from unprofiled baseline samples; compare their wall "
            "times as profiler overhead estimates only"
        ),
    }


class _DBOSRecorder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._last_outer_end: dict[int, int] = {}
        self.steps: list[dict[str, Any]] = []
        self.bodies: list[dict[str, Any]] = []
        self.gaps_ms: list[float] = []
        self.names_by_action: dict[str, set[str]] = defaultdict(set)

    def wrap_run(self, original: Callable[..., Any], executor: Any) -> Callable[..., Any]:
        @wraps(original)
        def measured(*args: Any, **kwargs: Any) -> Any:
            depth = getattr(self._local, "depth", 0)
            self._local.depth = depth + 1
            action = args[5] if len(args) > 5 else kwargs.get("action", "unknown")
            payload = args[6] if len(args) > 6 else kwargs.get("payload", {})
            started_wall = time.perf_counter_ns()
            started_process = time.process_time_ns()
            started_thread = time.thread_time_ns()
            if depth == 0:
                thread_id = threading.get_ident()
                previous_end = self._last_outer_end.get(thread_id)
                if previous_end is not None:
                    self.gaps_ms.append((started_wall - previous_end) / 1_000_000)
            try:
                return original(*args, **kwargs)
            finally:
                ended_wall = time.perf_counter_ns()
                ended_process = time.process_time_ns()
                ended_thread = time.thread_time_ns()
                identity = executor._d5_checkpoint_identity(action, payload)
                step_name = executor._step_name(f"d5-{action}", identity)
                with self._lock:
                    self.steps.append(
                        {
                            "action": action,
                            "depth": depth,
                            "step_name": step_name,
                            "wall_ns": ended_wall - started_wall,
                            "process_ns": ended_process - started_process,
                            "thread_ns": ended_thread - started_thread,
                        }
                    )
                    self.names_by_action[action].add(step_name)
                    if depth == 0:
                        self._last_outer_end[threading.get_ident()] = ended_wall
                self._local.depth = depth

        return measured

    def wrap_body(self, original: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(original)
        def measured(*args: Any, **kwargs: Any) -> Any:
            action = args[5] if len(args) > 5 else kwargs.get("action", "unknown")
            wall_started = time.perf_counter_ns()
            process_started = time.process_time_ns()
            thread_started = time.thread_time_ns()
            try:
                return original(*args, **kwargs)
            finally:
                with self._lock:
                    self.bodies.append(
                        {
                            "action": action,
                            "wall_ns": time.perf_counter_ns() - wall_started,
                            "process_ns": time.process_time_ns() - process_started,
                            "thread_ns": time.thread_time_ns() - thread_started,
                        }
                    )

        return measured


def _summarize_dbos(recorder: _DBOSRecorder) -> dict[str, Any]:
    actions = sorted({row["action"] for row in recorder.steps})
    rows: list[dict[str, Any]] = []
    for action in actions:
        steps = [row for row in recorder.steps if row["action"] == action]
        bodies = [row for row in recorder.bodies if row["action"] == action]
        step_wall = sorted(row["wall_ns"] / 1_000_000 for row in steps)
        body_wall = sorted(row["wall_ns"] / 1_000_000 for row in bodies)
        body_thread_cpu = [row["thread_ns"] / 1_000_000 for row in bodies]
        rows.append(
            {
                "action": action,
                "count": len(steps),
                "hashed_names_unique": len(recorder.names_by_action[action]),
                "step_helper_inclusive_wall_median_ms": round(statistics.median(step_wall), 3),
                "body_wall_median_ms": round(statistics.median(body_wall), 3)
                if body_wall
                else None,
                "body_thread_cpu_total_ms": round(sum(body_thread_cpu), 3),
            }
        )
    gaps = sorted(recorder.gaps_ms)
    return {
        "action_rows": rows,
        "outer_step_gaps_ms": {
            "count": len(gaps),
            "median": round(statistics.median(gaps), 3) if gaps else 0,
            "p90": round(_percentile(gaps, 0.90), 3),
            "max": round(max(gaps), 3) if gaps else 0,
        },
        "step_mapping": (
            "action -> existing _step_name(f'd5-{action}', action_identity); names omitted"
        ),
        "note": (
            "step_helper_inclusive includes serialization, hashes, DBOS wrapper, and a nested "
            "frame_timestamp for frame_enter/frame_close; action rows overlap when nested"
        ),
    }


def _run_dbos_sample() -> dict[str, Any]:
    from dbos import DBOS, SetWorkflowID

    from codex_bridge.workflows import (
        contracts,
        strict_executor,
        strict_variable_logic,
        structured_loops,
        workflow_compile_cache,
    )
    from codex_bridge.workflows.strict_variable_runtime import (
        StrictWorkflowVariableRuntimeAdapter,
    )
    from codex_bridge.workflows.worker import _dbos_config

    helpers = _load_i3b_test_helpers()
    recorder = _DBOSRecorder()
    book = TimerBook()
    # DBOS may retain its worker thread's final requests.sqlite handle after
    # destroy() on Windows. Keep the completed measurement if temporary cleanup
    # hits that lock; any leftover task-prefixed directory can be removed after
    # this process exits.
    with tempfile.TemporaryDirectory(
        prefix="codexbridge-issue232-dbos-", ignore_cleanup_errors=True
    ) as temp:
        root = Path(temp)
        state_root, run_id, workflow_id, allowed_roots = helpers._reserved_d5_run(root)
        original_run = strict_executor._run_d5_checkpoint_step
        original_body = strict_executor._d5_checkpoint_body
        original_connect = sqlite3.connect
        tracked_connections: list[sqlite3.Connection] = []
        state_uri = state_root.resolve().as_uri().casefold()

        @wraps(original_connect)
        def tracked_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            connection = original_connect(*args, **kwargs)
            database = args[0] if args else kwargs.get("database")
            if type(database) is str and database.casefold().startswith(state_uri):
                tracked_connections.append(connection)
            return connection

        strict_executor._d5_checkpoint_step.cache_clear()
        contracts._compile_contract_cached.cache_clear()
        strict_variable_logic._resolve_variable_declarations_cached.cache_clear()
        structured_loops._compile_structured_loop_plan_cached.cache_clear()
        workflow_compile_cache._compile_static_jq_cached.cache_clear()
        strict_executor._run_d5_checkpoint_step = recorder.wrap_run(original_run, strict_executor)
        strict_executor._d5_checkpoint_body = recorder.wrap_body(original_body)
        sqlite3.connect = tracked_connect  # type: ignore[assignment]
        database_path = root / "dbos.sqlite"
        output: dict[str, Any] | None = None
        try:
            with _instrument(book, close_connections_on_exit=False):
                wall_started = time.perf_counter_ns()
                process_started = time.process_time_ns()
                DBOS(config=_dbos_config(database_path))
                DBOS.launch()
                with SetWorkflowID(workflow_id):
                    handle = DBOS.start_workflow(
                        strict_executor._execute_d5_isolated_ows_workflow,
                        run_id,
                        str(state_root),
                        list(allowed_roots),
                    )
                result = handle.get_result()
                steps = DBOS.list_workflow_steps(workflow_id, load_output=False)
                adapter = StrictWorkflowVariableRuntimeAdapter.from_manifest_claim(
                    state_root,
                    run_id,
                    allowed_roots=allowed_roots,
                )
                ledger = adapter._store.inspect_ledger()
                result_value = result.get("result") if type(result) is dict else None
                output = {
                    "fixture": "existing minimal D5 pure-loop fixture",
                    "dbos_status": result.get("status") if type(result) is dict else None,
                    "result_values": result_value.get("values")
                    if type(result_value) is dict
                    else None,
                    "step_count": len(steps),
                    "frame_count": ledger.frame_count,
                    "mutation_count": ledger.mutation_count,
                    "fake_dispatch_count": 0,
                    "tracked_state_sqlite_connections": len(tracked_connections),
                    "timing": _summarize_dbos(recorder),
                    "end_to_end_wall_ms": round(
                        (time.perf_counter_ns() - wall_started) / 1_000_000, 3
                    ),
                    "end_to_end_process_cpu_ms": round(
                        (time.process_time_ns() - process_started) / 1_000_000, 3
                    ),
                    "compile_cache": _workflow_compile_cache_info(),
                    "nested_calls": book.summaries(),
                }
        finally:
            try:
                DBOS.destroy(workflow_completion_timeout_sec=5)
            except Exception:
                pass
            for connection in tracked_connections:
                try:
                    connection.close()
                except Exception:
                    pass
            sqlite3.connect = original_connect  # type: ignore[assignment]
            if output is not None:
                output["tracked_state_sqlite_connections_closed"] = len(tracked_connections)
            strict_executor._run_d5_checkpoint_step = original_run
            strict_executor._d5_checkpoint_body = original_body
            strict_executor._d5_checkpoint_step.cache_clear()
        if output is None:
            raise RuntimeError("isolated DBOS fixture produced no result")
        return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure D5 checkpoint overhead in isolated state")
    parser.add_argument(
        "--cprofile", action="store_true", help="also collect one thread-CPU cProfile run"
    )
    parser.add_argument(
        "--dbos", action="store_true", help="run the existing minimal pure D5 fixture in local DBOS"
    )
    args = parser.parse_args()
    if args.dbos and args.cprofile:
        parser.error("--dbos and --cprofile are separate diagnostic executions")
    output = _run_dbos_sample() if args.dbos else _run_profile(args)
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
