"""Shared Console composition primitives."""

from typing import Any

from .application import ConsoleApplication

__all__ = ["ConsoleApplication", "RuntimeBinding", "bind_runtime_services"]


def __getattr__(name: str) -> Any:
    if name in {"RuntimeBinding", "bind_runtime_services"}:
        from .runtime_binding import RuntimeBinding, bind_runtime_services

        return RuntimeBinding if name == "RuntimeBinding" else bind_runtime_services
    raise AttributeError(name)
