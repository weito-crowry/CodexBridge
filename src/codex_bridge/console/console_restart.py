from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any

from .bridge_process_recovery import (
    BridgeEndpoint,
    BridgeRuntimeConfig,
    ManagedBridgeIdentity,
)
from .runtime_launcher import DetachedLaunchResult
from .tunnel_supervisor import TunnelProcessHandoff

CONSOLE_RESTART_HANDOFF_ENV = "CODEX_BRIDGE_CONSOLE_RESTART_HANDOFF"


@dataclass(frozen=True, slots=True)
class ConsoleRestartHandoff:
    parent_pid: int
    parent_creation_time_100ns: int | None
    managed_launch: bool
    control_token: str | None
    detached_pid: int | None
    detached_process_creation_time_100ns: int | None
    managed_bridge_identity: ManagedBridgeIdentity | None
    managed_bridge_runtime_config: BridgeRuntimeConfig | None
    launch_generation: int
    tunnel: TunnelProcessHandoff | None

    def to_environment_value(self) -> str:
        identity = self.managed_bridge_identity
        runtime_config = self.managed_bridge_runtime_config
        value = {
            "version": 1,
            "parent_pid": self.parent_pid,
            "parent_creation_time_100ns": self.parent_creation_time_100ns,
            "managed_launch": self.managed_launch,
            "control_token": self.control_token,
            "detached_pid": self.detached_pid,
            "detached_process_creation_time_100ns": self.detached_process_creation_time_100ns,
            "launch_generation": self.launch_generation,
            "managed_bridge_identity": (
                None
                if identity is None
                else {
                    "pid": identity.pid,
                    "creation_time_100ns": identity.creation_time_100ns,
                    "image_path": identity.image_path,
                    "generation": identity.generation,
                    "runtime_config": _runtime_config_to_dict(identity.runtime_config),
                }
            ),
            "managed_bridge_runtime_config": (
                None if runtime_config is None else _runtime_config_to_dict(runtime_config)
            ),
            "tunnel": None if self.tunnel is None else self.tunnel.to_dict(),
        }
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_environment(cls, environ: MutableMapping[str, str]) -> ConsoleRestartHandoff | None:
        raw_value = environ.pop(CONSOLE_RESTART_HANDOFF_ENV, None)
        if raw_value is None:
            return None
        try:
            value = json.loads(raw_value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Console restart handoff is invalid") from exc
        if not isinstance(value, Mapping) or value.get("version") != 1:
            raise ValueError("Console restart handoff version is unsupported")
        parent_pid = _positive_int(value.get("parent_pid"))
        if parent_pid is None:
            raise ValueError("Console restart handoff parent PID is invalid")
        parent_creation_time = _optional_nonnegative_int(value.get("parent_creation_time_100ns"))
        managed_launch = value.get("managed_launch")
        if not isinstance(managed_launch, bool):
            raise ValueError("Console restart handoff ownership state is invalid")
        token = value.get("control_token")
        if token is not None and not isinstance(token, str):
            raise ValueError("Console restart handoff control token is invalid")
        detached_pid = _optional_positive_int(value.get("detached_pid"))
        detached_creation = _optional_nonnegative_int(
            value.get("detached_process_creation_time_100ns")
        )
        launch_generation = _nonnegative_int(value.get("launch_generation"))
        if launch_generation is None:
            raise ValueError("Console restart launch generation is invalid")
        identity_value = value.get("managed_bridge_identity")
        identity = _managed_bridge_identity_from_dict(identity_value)
        runtime_config_value = value.get("managed_bridge_runtime_config")
        runtime_config = _runtime_config_from_dict(runtime_config_value)
        tunnel_value = value.get("tunnel")
        tunnel = None if tunnel_value is None else TunnelProcessHandoff.from_dict(tunnel_value)
        return cls(
            parent_pid=parent_pid,
            parent_creation_time_100ns=parent_creation_time,
            managed_launch=managed_launch,
            control_token=token,
            detached_pid=detached_pid,
            detached_process_creation_time_100ns=detached_creation,
            managed_bridge_identity=identity,
            managed_bridge_runtime_config=runtime_config,
            launch_generation=launch_generation,
            tunnel=tunnel,
        )


ProcessIdentityReader = Callable[..., Mapping[str, object] | None]
Sleeper = Callable[[float], None]


def wait_for_restart_parent_exit(
    handoff: ConsoleRestartHandoff,
    *,
    process_identity_reader: ProcessIdentityReader | None = None,
    sleep: Sleeper = time.sleep,
) -> None:
    if process_identity_reader is None:
        if os.name == "nt":
            from ..workflows.process_identity import get_process_identity

            process_identity_reader = get_process_identity
        else:
            process_identity_reader = _read_posix_process_identity
    while True:
        try:
            identity = process_identity_reader(handoff.parent_pid, include_image_path=False)
        except (OSError, RuntimeError):
            sleep(0.05)
            continue
        if identity is None:
            return
        creation_time = identity.get("creation_time_100ns")
        if (
            handoff.parent_creation_time_100ns is not None
            and isinstance(creation_time, int)
            and not isinstance(creation_time, bool)
            and creation_time != handoff.parent_creation_time_100ns
        ):
            return
        if identity.get("active") is False:
            return
        sleep(0.05)


def _read_posix_process_identity(
    process_id: int,
    *,
    include_image_path: bool,
) -> Mapping[str, object] | None:
    del include_image_path
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return None
    return {"active": True}


class ConsoleRestartLauncher:
    """Start a replacement Console with its short-lived runtime handoff in the environment."""

    def __init__(
        self,
        *,
        process_factory: Callable[..., Any] | None = None,
        environment_factory: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._process_factory = process_factory or subprocess.Popen
        self._environment_factory = environment_factory or os.environ.copy
        self._processes: dict[int, Any] = {}

    def launch(
        self,
        handoff: ConsoleRestartHandoff,
        *,
        program: str | None = None,
        arguments: Sequence[str] | None = None,
    ) -> DetachedLaunchResult:
        command = [sys.argv[0] if program is None else program]
        command.extend(sys.argv[1:] if arguments is None else arguments)
        environment = dict(self._environment_factory())
        environment[CONSOLE_RESTART_HANDOFF_ENV] = handoff.to_environment_value()
        if bool(getattr(sys, "frozen", False)):
            environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        options: dict[str, Any] = {
            "env": environment,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "shell": False,
            "close_fds": True,
        }
        if os.name == "nt":
            options["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            options["start_new_session"] = True
        process = self._process_factory(command, **options)
        process_id = getattr(process, "pid", None)
        pid = (
            process_id
            if isinstance(process_id, int) and not isinstance(process_id, bool) and process_id > 0
            else None
        )
        if pid is not None:
            self._processes[pid] = process
        return DetachedLaunchResult(True, pid)

    def cancel(self, process_id: int | None) -> None:
        if process_id is None:
            return
        process = self._processes.pop(process_id, None)
        if process is None or process.poll() is not None:
            return
        process.terminate()


def current_process_creation_time_100ns() -> int | None:
    try:
        from ..workflows.process_identity import get_process_identity

        identity = get_process_identity(os.getpid(), include_image_path=False)
    except (OSError, RuntimeError):
        return None
    if identity is None:
        return None
    value = identity.get("creation_time_100ns")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _managed_bridge_identity_from_dict(value: object) -> ManagedBridgeIdentity | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("Console restart Bridge ownership is invalid")
    pid = _positive_int(value.get("pid"))
    generation = _nonnegative_int(value.get("generation"))
    creation_time = _optional_nonnegative_int(value.get("creation_time_100ns"))
    image_path = value.get("image_path")
    runtime_config = _runtime_config_from_dict(value.get("runtime_config"))
    if pid is None or generation is None or runtime_config is None:
        raise ValueError("Console restart Bridge ownership is incomplete")
    if image_path is not None and not isinstance(image_path, str):
        raise ValueError("Console restart Bridge image path is invalid")
    return ManagedBridgeIdentity(pid, creation_time, image_path, generation, runtime_config)


def _runtime_config_to_dict(value: BridgeRuntimeConfig) -> dict[str, object]:
    return {
        "endpoints": [
            {"name": endpoint.name, "host": endpoint.host, "port": endpoint.port}
            for endpoint in value.endpoints
        ],
        "shutdown_grace_seconds": value.shutdown_grace_seconds,
    }


def _runtime_config_from_dict(value: object) -> BridgeRuntimeConfig | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("Console restart Bridge configuration is invalid")
    endpoint_values = value.get("endpoints")
    grace = value.get("shutdown_grace_seconds")
    if not isinstance(endpoint_values, list) or len(endpoint_values) != 2:
        raise ValueError("Console restart Bridge endpoints are invalid")
    if isinstance(grace, bool) or not isinstance(grace, (int, float)) or grace < 0:
        raise ValueError("Console restart Bridge shutdown grace is invalid")
    endpoints: list[BridgeEndpoint] = []
    for endpoint_value in endpoint_values:
        if not isinstance(endpoint_value, Mapping):
            raise ValueError("Console restart Bridge endpoint is invalid")
        name = endpoint_value.get("name")
        host = endpoint_value.get("host")
        port = _positive_int(endpoint_value.get("port"))
        if not isinstance(name, str) or not isinstance(host, str) or port is None or port > 65_535:
            raise ValueError("Console restart Bridge endpoint is invalid")
        endpoints.append(BridgeEndpoint(name, host, port))
    return BridgeRuntimeConfig((endpoints[0], endpoints[1]), float(grace))


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _optional_positive_int(value: object) -> int | None:
    return None if value is None else _positive_int(value)


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _optional_nonnegative_int(value: object) -> int | None:
    return None if value is None else _nonnegative_int(value)
