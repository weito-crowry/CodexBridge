from __future__ import annotations

import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from codex_bridge.console.bridge_process_recovery import (
    BridgeEndpoint,
    BridgeRuntimeConfig,
    EndpointListenerObservation,
    ListenerState,
    ManagedBridgeIdentity,
    ProcessState,
    observe_endpoint_listeners,
    observe_managed_listener_child,
    observe_managed_process,
    resolve_bridge_runtime_config,
)


class _FakePsutil:
    CONN_LISTEN = "LISTEN"

    def __init__(self, rows: list[object] | None = None, error: Exception | None = None) -> None:
        self.rows = rows or []
        self.error = error

    def net_connections(self, *, kind: str) -> list[object]:
        assert kind == "tcp"
        if self.error is not None:
            raise self.error
        return self.rows


def _connection(host: str, port: int, pid: int | None) -> object:
    return SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(ip=host, port=port), pid=pid)


def test_listener_observation_distinguishes_free_owned_foreign_and_unknown() -> None:
    endpoints = (
        BridgeEndpoint("mcp", "127.0.0.1", 39101),
        BridgeEndpoint("ui", "127.0.0.1", 39102),
    )
    psutil = _FakePsutil(
        [
            _connection("127.0.0.1", 39101, 4321),
            _connection("0.0.0.0", 39102, 9876),
        ]
    )

    observed = observe_endpoint_listeners(endpoints, managed_pid=4321, psutil_module=psutil)

    assert observed[0].state is ListenerState.OWNED
    assert observed[0].owner_pids == (4321,)
    assert observed[1].state is ListenerState.FOREIGN
    assert observed[1].owner_pids == (9876,)

    free = observe_endpoint_listeners(endpoints, managed_pid=None, psutil_module=_FakePsutil([]))
    assert tuple(row.state for row in free) == (ListenerState.FREE, ListenerState.FREE)

    unknown = observe_endpoint_listeners(
        endpoints,
        managed_pid=4321,
        psutil_module=_FakePsutil(error=PermissionError("listener query denied")),
    )
    assert tuple(row.state for row in unknown) == (ListenerState.UNKNOWN, ListenerState.UNKNOWN)


@pytest.mark.parametrize(
    ("listener_host", "endpoint_host", "expected"),
    [
        ("0.0.0.0", "127.0.0.1", ListenerState.FOREIGN),
        ("::", "127.0.0.1", ListenerState.FOREIGN),
        ("::ffff:127.0.0.1", "127.0.0.1", ListenerState.FOREIGN),
        ("127.0.0.1", "0.0.0.0", ListenerState.FOREIGN),
        ("127.0.0.1", "::", ListenerState.FOREIGN),
        ("::1", "localhost", ListenerState.FOREIGN),
    ],
)
def test_listener_observation_accounts_for_wildcards_and_localhost(
    listener_host: str, endpoint_host: str, expected: ListenerState
) -> None:
    endpoint = BridgeEndpoint("mcp", endpoint_host, 39200)
    observed = observe_endpoint_listeners(
        (endpoint,),
        managed_pid=None,
        psutil_module=_FakePsutil([_connection(listener_host, 39200, 7001)]),
    )

    assert observed[0].state is expected
    assert observed[0].owner_pids == (7001,)


def test_listener_owner_without_pid_and_unresolvable_host_are_unknown() -> None:
    endpoint = BridgeEndpoint("mcp", "127.0.0.1", 39201)
    missing_pid = observe_endpoint_listeners(
        (endpoint,),
        managed_pid=1,
        psutil_module=_FakePsutil([_connection("127.0.0.1", 39201, None)]),
    )
    unresolved = observe_endpoint_listeners(
        (BridgeEndpoint("mcp", "bridge.internal.example", 39201),),
        managed_pid=None,
        psutil_module=_FakePsutil([]),
    )

    assert missing_pid[0].state is ListenerState.UNKNOWN
    assert unresolved[0].state is ListenerState.UNKNOWN


def test_runtime_endpoint_resolution_uses_effective_nondefault_config(tmp_path) -> None:
    config_path = tmp_path / "bridge.toml"
    config_path.write_text(
        "[bridge]\nhost = '127.0.0.1'\nport = 39111\nshutdown_grace_seconds = 0.4\n"
        "[console]\nui_port = 39112\n",
        encoding="utf-8",
    )
    console_config = SimpleNamespace(
        port=39113,
        host="127.0.0.1",
        config_mode="explicit",
        config_path=str(config_path),
    )

    runtime = resolve_bridge_runtime_config(console_config, environ={})

    assert runtime.endpoints == (
        BridgeEndpoint("mcp", "127.0.0.1", 39111),
        BridgeEndpoint("ui", "127.0.0.1", 39113),
    )
    assert runtime.shutdown_grace_seconds == 0.4


def test_process_observation_distinguishes_reuse_mismatch_and_access_denied() -> None:
    identity = ManagedBridgeIdentity(
        pid=4321,
        creation_time_100ns=11,
        image_path="C:/bridge/python.exe",
        generation=4,
        runtime_config=BridgeRuntimeConfig(
            endpoints=(
                BridgeEndpoint("mcp", "127.0.0.1", 39121),
                BridgeEndpoint("ui", "127.0.0.1", 39122),
            ),
            shutdown_grace_seconds=0.2,
        ),
    )

    assert (
        observe_managed_process(
            identity,
            process_reader=lambda _pid: {
                "creation_time_100ns": 12,
                "image_path": "C:/bridge/python.exe",
                "active": True,
            },
        )
        is ProcessState.REUSED
    )
    assert (
        observe_managed_process(
            identity,
            process_reader=lambda _pid: {
                "creation_time_100ns": 11,
                "image_path": "C:/other/python.exe",
                "active": True,
            },
        )
        is ProcessState.IDENTITY_MISMATCH
    )

    def denied(_pid: int) -> None:
        raise PermissionError("query denied")

    assert observe_managed_process(identity, process_reader=denied) is ProcessState.UNKNOWN


def test_managed_listener_child_requires_matching_parent_generation_and_image() -> None:
    identity = ManagedBridgeIdentity(
        pid=4321,
        creation_time_100ns=100,
        image_path="C:/bridge/python.exe",
        generation=4,
        runtime_config=BridgeRuntimeConfig(
            endpoints=(
                BridgeEndpoint("mcp", "127.0.0.1", 39121),
                BridgeEndpoint("ui", "127.0.0.1", 39122),
            ),
            shutdown_grace_seconds=0.2,
        ),
    )
    listeners = (
        EndpointListenerObservation(
            BridgeEndpoint("mcp", "127.0.0.1", 39121), ListenerState.FOREIGN, (9876,)
        ),
        EndpointListenerObservation(BridgeEndpoint("ui", "127.0.0.1", 39122), ListenerState.FREE),
    )
    process_rows = {
        4321: {
            "creation_time_100ns": 100,
            "image_path": "C:/bridge/python.exe",
            "active": True,
        },
        9876: {
            "creation_time_100ns": 101,
            "image_path": "C:/base/python.exe",
            "active": True,
            "parent_pid": 4321,
        },
    }

    target = observe_managed_listener_child(identity, listeners, process_reader=process_rows.get)

    assert target is not None
    assert target.pid == 9876
    assert target.parent_pid == 4321
    assert target.parent_creation_time_100ns == 100
    assert (
        observe_managed_listener_child(
            identity,
            listeners,
            process_reader=lambda pid: (
                process_rows[pid] | ({"creation_time_100ns": 99} if pid == 9876 else {})
            ),
        )
        is None
    )
    assert (
        observe_managed_listener_child(
            identity,
            listeners,
            process_reader=lambda pid: (
                process_rows[pid] | ({"parent_pid": 9877} if pid == 9876 else {})
            ),
        )
        is None
    )


@pytest.mark.skipif(sys.platform != "win32", reason="native handle validation is Windows-only")
def test_native_termination_revalidates_launch_identity_and_releases_ephemeral_listener(
    tmp_path,
) -> None:
    from codex_bridge.workflows.process_identity import (
        get_process_identity,
        terminate_process_if_identity,
    )

    ready_file = tmp_path / "child-ready.txt"
    child_code = (
        "import pathlib, socket, time; "
        "s=socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); "
        "pathlib.Path(r'" + str(ready_file) + "').write_text(str(s.getsockname()[1])); "
        "time.sleep(120)"
    )
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", child_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists(), "temporary child did not publish its ephemeral port"
        port = int(ready_file.read_text(encoding="utf-8"))
        identity = get_process_identity(child.pid)
        assert identity is not None and identity["active"] is True
        root_creation_time = identity["creation_time_100ns"]
        root_image_path = identity["image_path"]
        assert isinstance(root_creation_time, int)
        assert isinstance(root_image_path, str)
        root_identity = ManagedBridgeIdentity(
            pid=child.pid,
            creation_time_100ns=root_creation_time,
            image_path=root_image_path,
            generation=1,
            runtime_config=BridgeRuntimeConfig(
                endpoints=(
                    BridgeEndpoint("mcp", "127.0.0.1", port),
                    BridgeEndpoint("ui", "127.0.0.1", 0),
                ),
                shutdown_grace_seconds=0.1,
            ),
        )
        raw_listeners = observe_endpoint_listeners(
            (BridgeEndpoint("mcp", "127.0.0.1", port),), managed_pid=child.pid
        )
        target = observe_managed_listener_child(root_identity, raw_listeners)
        listener_identity = get_process_identity(raw_listeners[0].owner_pids[0])
        assert target is not None, (
            f"listener ownership could not be tied to launch PID {child.pid}; "
            f"listeners={raw_listeners!r} child={listener_identity!r} parent={identity!r}"
        )
        assert target.pid == raw_listeners[0].owner_pids[0]
        listeners = observe_endpoint_listeners(
            (BridgeEndpoint("mcp", "127.0.0.1", port),),
            managed_pid=child.pid,
            managed_pids={target.pid},
        )
        assert listeners[0].state is ListenerState.OWNED
        assert listeners[0].owner_pids == (target.pid,)
        listener_identity = get_process_identity(target.pid)
        assert listener_identity is not None
        creation_time = listener_identity["creation_time_100ns"]
        image_path = listener_identity["image_path"]
        assert isinstance(creation_time, int)
        assert isinstance(image_path, str)

        with pytest.raises(RuntimeError, match="reused PID"):
            terminate_process_if_identity(
                child.pid,
                expected_creation_time_100ns=creation_time + 1,
                expected_image_path=image_path,
            )
        assert child.poll() is None

        with pytest.raises(RuntimeError, match="parent identity changed"):
            terminate_process_if_identity(
                target.pid,
                expected_creation_time_100ns=creation_time,
                expected_image_path=image_path,
                expected_parent_pid=child.pid,
                expected_parent_creation_time_100ns=root_creation_time + 1,
            )
        assert child.poll() is None

        with pytest.raises(RuntimeError, match="parent changed"):
            terminate_process_if_identity(
                target.pid,
                expected_creation_time_100ns=creation_time,
                expected_image_path=image_path,
                expected_parent_pid=child.pid + 1,
                expected_parent_creation_time_100ns=root_creation_time,
            )
        assert child.poll() is None

        assert terminate_process_if_identity(
            target.pid,
            expected_creation_time_100ns=creation_time,
            expected_image_path=image_path,
            expected_parent_pid=child.pid,
            expected_parent_creation_time_100ns=root_creation_time,
        )
        child.wait(timeout=5.0)

        deadline = time.monotonic() + 5.0
        while True:
            with socket.socket() as probe:
                probe.settimeout(0.1)
                result = probe.connect_ex(("127.0.0.1", port))
            if result != 0:
                break
            assert time.monotonic() < deadline, "ephemeral listener remained available"
            time.sleep(0.02)
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5.0)
