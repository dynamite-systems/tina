"""Executor adapters: how the dispatcher enqueues workers."""

from __future__ import annotations

from collections.abc import Mapping

from tina.config import EXECUTORS, Config, ExecutorKind, SandboxLifecycleMode
from tina.executors.base import Executor, ExecutorError
from tina.executors.cloudrun import CloudRunExecutor
from tina.executors.local import LocalExecutor
from tina.executors.sandbox import (
    SANDBOX_ID_ENV,
    AsyncSandboxDriver,
    BuiltInSandboxDriver,
    CheckpointRef,
    EgressProxyEnv,
    ExecResult,
    ExecSpec,
    OutputCallback,
    SandboxDriver,
    SandboxDriverFactory,
    SandboxError,
    SandboxExecutor,
    SandboxInfo,
    SandboxLeaseError,
    SandboxNotFoundError,
    SandboxSpec,
    SandboxState,
    SandboxStateError,
    SandboxTimeoutError,
    StatefulExecutor,
    TokenMinter,
    build_sandbox_env,
    mint_egress_token,
    sandbox_id_for,
)
from tina.executors.sandbox_drivers import InMemorySandboxDriver, LocalSandboxDriver

__all__ = [
    "AsyncSandboxDriver",
    "BuiltInSandboxDriver",
    "CheckpointRef",
    "CloudRunExecutor",
    "EgressProxyEnv",
    "ExecResult",
    "ExecSpec",
    "Executor",
    "ExecutorError",
    "InMemorySandboxDriver",
    "LocalExecutor",
    "LocalSandboxDriver",
    "OutputCallback",
    "SANDBOX_ID_ENV",
    "SandboxDriver",
    "SandboxDriverFactory",
    "SandboxError",
    "SandboxExecutor",
    "SandboxInfo",
    "SandboxLeaseError",
    "SandboxLifecycleMode",
    "SandboxNotFoundError",
    "SandboxSpec",
    "SandboxState",
    "SandboxStateError",
    "SandboxTimeoutError",
    "StatefulExecutor",
    "TokenMinter",
    "build",
    "build_sandbox_env",
    "mint_egress_token",
    "sandbox_id_for",
]


def build(
    config: Config,
    *,
    sandbox_driver: SandboxDriver | None = None,
    sandbox_drivers: Mapping[str, SandboxDriverFactory] | None = None,
) -> Executor:
    match config.executor:
        case ExecutorKind.LOCAL:
            return LocalExecutor(config_path=config.path, env=config.worker_env)
        case ExecutorKind.CLOUDRUN:
            return CloudRunExecutor(config.cloudrun_options(), config.path, env=config.worker_env)
        case ExecutorKind.SANDBOX:
            return SandboxExecutor(
                config.sandbox_options(),
                config.path,
                driver=sandbox_driver,
                driver_factories=sandbox_drivers,
                env=config.worker_env,
            )
        case _:
            raise ExecutorError(
                f"unknown executor {config.executor!r}",
                fix=f"Set executor to one of: {', '.join(EXECUTORS)}.",
            )
