"""Sub-agent spawning: executor protocol, backend registry and the subprocess backend."""

from __future__ import annotations

from seawall.subagents.registry import BackendRegistry, get_backend_registry
from seawall.subagents.subprocess_backend import SubprocessBackend
from seawall.subagents.types import (
    BackendType,
    SpawnResult,
    SubagentExecutor,
    SubagentMessage,
    SubagentSpawnConfig,
)

__all__ = [
    "BackendRegistry",
    "BackendType",
    "SpawnResult",
    "SubagentExecutor",
    "SubagentMessage",
    "SubagentSpawnConfig",
    "SubprocessBackend",
    "get_backend_registry",
]
