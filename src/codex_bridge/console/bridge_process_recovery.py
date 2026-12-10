from __future__ import annotations

import ctypes
import importlib
import ipaddress
import os
import socket
import struct
import sys
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..config import MANAGED_CONFIG_ENVIRONMENT_KEYS, BridgeConfig


class ListenerState(StrEnum):
    FREE = "free"
    OWNED = "owned"
    FOREIGN = "foreign"
    UNKNOWN = "unknown"


class ProcessState(StrEnum):
    ACTIVE = "active"
    EXITED = "exited"
    REUSED = "reused"
    IDENTITY_MISMATCH = "identity_mismatch"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class BridgeEndpoint:
    name: str
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class BridgeRuntimeConfig:
    endpoints: tuple[BridgeEndpoint, BridgeEndpoint]
    shutdown_grace_seconds: float


@dataclass(frozen=True, slots=True)
class EndpointListenerObservation:
    endpoint: BridgeEndpoint
    state: ListenerState
    owner_pids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ManagedBridgeIdentity:
    pid: int
    creation_time_100ns: int | None
    image_path: str | None
    generation: int
    runtime_config: BridgeRuntimeConfig


@dataclass(frozen=True, slots=True)
class ManagedProcessTarget:
    pid: int
    creation_time_100ns: int
    image_path: str | None
    parent_pid: int | None = None
    parent_creation_time_100ns: int | None = None


class _MibTcpRowOwnerPid(ctypes.Structure):
    _fields_ = [
        ("dwState", ctypes.c_uint32),
        ("dwLocalAddr", ctypes.c_uint32),
        ("dwLocalPort", ctypes.c_uint32),
        ("dwRemoteAddr", ctypes.c_uint32),
        ("dwRemotePort", ctypes.c_uint32),
        ("dwOwningPid", ctypes.c_uint32),
    ]


class _MibTcp6RowOwnerPid(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16),
        ("dwLocalScopeId", ctypes.c_uint32),
        ("dwLocalPort", ctypes.c_uint32),
        ("ucRemoteAddr", ctypes.c_ubyte * 16),
        ("dwRemoteScopeId", ctypes.c_uint32),
        ("dwRemotePort", ctypes.c_uint32),
        ("dwState", ctypes.c_uint32),
        ("dwOwningPid", ctypes.c_uint32),
    ]


def _windows_listener_rows() -> list[tuple[str, int, int | None]] | None:
    if sys.platform != "win32":
        return None

    try:
        ip_helper = ctypes.WinDLL("iphlpapi", use_last_error=True)
        get_extended_tcp_table = ip_helper.GetExtendedTcpTable
    except (AttributeError, OSError):
        return None
    get_extended_tcp_table.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_int32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    get_extended_tcp_table.restype = ctypes.c_uint32

    listener_rows: list[tuple[str, int, int | None]] = []
    for address_family, row_type in (
        (socket.AF_INET, _MibTcpRowOwnerPid),
        (socket.AF_INET6, _MibTcp6RowOwnerPid),
    ):
        size = ctypes.c_uint32()
        status = get_extended_tcp_table(None, ctypes.byref(size), 0, address_family, 3, 0)
        if status not in (0, 122):  # NO_ERROR or ERROR_INSUFFICIENT_BUFFER
            return None
        for _attempt in range(3):
            if size.value == 0:
                break
            buffer = ctypes.create_string_buffer(size.value)
            status = get_extended_tcp_table(buffer, ctypes.byref(size), 0, address_family, 3, 0)
            if status == 122:
                continue
            if status != 0:
                return None
            count = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint32))[0]
            if count > (size.value - ctypes.sizeof(ctypes.c_uint32)) // ctypes.sizeof(row_type):
                return None
            rows = (row_type * count).from_buffer(buffer, ctypes.sizeof(ctypes.c_uint32))
            for row in rows:
                if address_family == socket.AF_INET:
                    local_host = socket.inet_ntoa(struct.pack("<I", row.dwLocalAddr))
                else:
                    local_host = socket.inet_ntop(socket.AF_INET6, bytes(row.ucLocalAddr))
                local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
                owner_pid = int(row.dwOwningPid)
                listener_rows.append((local_host, local_port, owner_pid if owner_pid > 0 else None))
            break
        else:
            return None
    return listener_rows


def observe_managed_process(
    identity: ManagedBridgeIdentity,
    *,
    process_reader: Callable[..., Mapping[str, object] | None] | None = None,
) -> ProcessState:
    if identity.creation_time_100ns is None:
        return ProcessState.UNKNOWN
    if process_reader is None:
        from ..workflows.process_identity import get_process_identity

        process_reader = get_process_identity

    try:
        actual = process_reader(identity.pid)
    except (OSError, RuntimeError):
        return ProcessState.UNKNOWN
    if actual is None:
        return ProcessState.EXITED
    creation_time = actual.get("creation_time_100ns")
    if isinstance(creation_time, bool) or not isinstance(creation_time, int):
        return ProcessState.UNKNOWN
    if creation_time != identity.creation_time_100ns:
        return ProcessState.REUSED
    if actual.get("active") is False:
        return ProcessState.EXITED
    if actual.get("active") is not True:
        return ProcessState.UNKNOWN
    image_path = actual.get("image_path")
    if identity.image_path is not None:
        if not isinstance(image_path, str):
            return ProcessState.UNKNOWN
        if os.path.normcase(image_path) != os.path.normcase(identity.image_path):
            return ProcessState.IDENTITY_MISMATCH
    return ProcessState.ACTIVE


def observe_managed_listener_child(
    identity: ManagedBridgeIdentity,
    listeners: tuple[EndpointListenerObservation, ...],
    *,
    process_reader: Callable[..., Mapping[str, object] | None] | None = None,
) -> ManagedProcessTarget | None:
    """Recognize one direct launch child that owns the configured listener ports."""
    if identity.creation_time_100ns is None:
        return None
    if process_reader is None:
        from ..workflows.process_identity import get_process_identity

        process_reader = get_process_identity

    if any(item.state is ListenerState.UNKNOWN for item in listeners):
        return None
    owner_pids = {pid for item in listeners for pid in item.owner_pids}
    candidate_pids = owner_pids - {identity.pid}
    if len(candidate_pids) != 1:
        return None
    child_pid = next(iter(candidate_pids))
    try:
        parent = process_reader(identity.pid)
        child = process_reader(child_pid)
    except (OSError, RuntimeError):
        return None
    if parent is None or child is None:
        return None
    parent_creation = parent.get("creation_time_100ns")
    child_creation = child.get("creation_time_100ns")
    parent_active = parent.get("active")
    child_active = child.get("active")
    parent_image = parent.get("image_path")
    child_image = child.get("image_path")
    if (
        isinstance(parent_creation, bool)
        or not isinstance(parent_creation, int)
        or parent_creation != identity.creation_time_100ns
        or parent_active not in {True, False}
        or isinstance(child_creation, bool)
        or not isinstance(child_creation, int)
        or child_creation <= parent_creation
        or child_active is not True
        or child.get("parent_pid") != identity.pid
        or not isinstance(child_image, str)
    ):
        return None
    # A venv launcher can start a child from the base Python installation.
    # The child is still managed only when the exact launch process is its parent.
    if isinstance(parent_image, str) and identity.image_path is not None:
        if os.path.normcase(parent_image) != os.path.normcase(identity.image_path):
            return None
    return ManagedProcessTarget(
        pid=child_pid,
        creation_time_100ns=child_creation,
        image_path=child_image,
        parent_pid=identity.pid,
        parent_creation_time_100ns=parent_creation,
    )


def resolve_bridge_runtime_config(
    console_config: object,
    *,
    environ: Mapping[str, str] | None = None,
) -> BridgeRuntimeConfig:
    values = dict(os.environ if environ is None else environ)
    mode = getattr(console_config, "config_mode", "legacy")
    config_path = getattr(console_config, "config_path", None)
    if mode == "managed":
        for variable in MANAGED_CONFIG_ENVIRONMENT_KEYS:
            values.pop(variable, None)
    if mode in {"managed", "explicit"} and isinstance(config_path, str) and config_path:
        values["CODEX_BRIDGE_CONFIG"] = config_path
    ui_port = getattr(console_config, "port", None)
    if isinstance(ui_port, bool) or not isinstance(ui_port, int):
        raise ValueError("Console UI port is unavailable")
    settings = BridgeConfig.from_sources(environ=values, explicit_ui_port=ui_port)
    return BridgeRuntimeConfig(
        endpoints=(
            BridgeEndpoint("mcp", settings.host, settings.port),
            BridgeEndpoint("ui", "127.0.0.1", settings.ui_port),
        ),
        shutdown_grace_seconds=settings.shutdown_grace_seconds,
    )


def observe_endpoint_listeners(
    endpoints: tuple[BridgeEndpoint, ...],
    *,
    managed_pid: int | None,
    managed_pids: Collection[int] | None = None,
    psutil_module: object | None = None,
) -> tuple[EndpointListenerObservation, ...]:
    if psutil_module is None and os.name == "nt":
        try:
            rows = _windows_listener_rows()
        except Exception:
            rows = None
        if rows is None:
            return tuple(
                EndpointListenerObservation(endpoint, ListenerState.UNKNOWN)
                for endpoint in endpoints
            )
    else:
        if psutil_module is None:
            psutil_module = importlib.import_module("psutil")
        psutil_api: Any = psutil_module
        try:
            connections = psutil_api.net_connections(kind="tcp")
        except Exception:
            return tuple(
                EndpointListenerObservation(endpoint, ListenerState.UNKNOWN)
                for endpoint in endpoints
            )
        rows = []
        for connection in connections:
            if getattr(connection, "status", None) != psutil_api.CONN_LISTEN:
                continue
            local_address = _local_address(getattr(connection, "laddr", None))
            if local_address is not None:
                rows.append((*local_address, getattr(connection, "pid", None)))

    observations: list[EndpointListenerObservation] = []
    known_managed_pids = set(managed_pids or ())
    if managed_pid is not None:
        known_managed_pids.add(managed_pid)
    for endpoint in endpoints:
        endpoint_addresses = _endpoint_addresses(endpoint.host)
        if endpoint_addresses is None:
            observations.append(EndpointListenerObservation(endpoint, ListenerState.UNKNOWN))
            continue
        owners: set[int] = set()
        unknown_owner = False
        matched = False
        for local_host, local_port, owner in rows:
            if local_port != endpoint.port:
                continue
            matches = _listener_matches(local_host, endpoint_addresses)
            if matches is None:
                matched = True
                unknown_owner = True
                continue
            if not matches:
                continue
            matched = True
            if isinstance(owner, bool) or not isinstance(owner, int) or owner < 1:
                unknown_owner = True
            else:
                owners.add(owner)

        ordered_owners = tuple(sorted(owners))
        if not matched:
            state = ListenerState.FREE
        elif unknown_owner:
            state = ListenerState.UNKNOWN
        elif ordered_owners and set(ordered_owners).issubset(known_managed_pids):
            state = ListenerState.OWNED
        else:
            state = ListenerState.FOREIGN
        observations.append(EndpointListenerObservation(endpoint, state, ordered_owners))
    return tuple(observations)


def _endpoint_addresses(
    host: str,
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...] | None:
    value = host.strip().strip("[]")
    if value.casefold() == "localhost":
        return (ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1"))
    try:
        return (ipaddress.ip_address(value),)
    except ValueError:
        return None


def _local_address(value: object) -> tuple[str, int] | None:
    if value is None:
        return None
    host = getattr(value, "ip", None)
    port = getattr(value, "port", None)
    if host is None and isinstance(value, tuple) and len(value) >= 2:
        host, port = value[0], value[1]
    if not isinstance(host, str) or isinstance(port, bool) or not isinstance(port, int):
        return None
    return host.split("%", 1)[0], port


def _listener_matches(
    listener_host: str,
    endpoint_addresses: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...],
) -> bool | None:
    try:
        listener = ipaddress.ip_address(listener_host.split("%", 1)[0])
    except ValueError:
        return None
    for endpoint in endpoint_addresses:
        if listener.version == endpoint.version:
            if listener.is_unspecified or endpoint.is_unspecified or listener == endpoint:
                return True
        elif listener.version == 6 and listener.is_unspecified:
            # A dual-stack IPv6 wildcard may also own IPv4 addresses.
            return True
        elif endpoint.version == 6 and endpoint.is_unspecified:
            # An IPv6 wildcard bind may conflict with IPv4 listeners.
            return True
        elif listener.version == 6 and endpoint.version == 4:
            mapped_listener = listener.ipv4_mapped
            if mapped_listener is not None and (
                mapped_listener.is_unspecified or mapped_listener == endpoint
            ):
                return True
        elif listener.version == 4 and endpoint.version == 6:
            mapped_endpoint = endpoint.ipv4_mapped
            if mapped_endpoint is not None and (
                listener.is_unspecified or listener == mapped_endpoint
            ):
                return True
    return False
