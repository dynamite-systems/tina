"""Executor adapters: how the dispatcher enqueues workers."""

from __future__ import annotations

from tina.config import EXECUTORS, Config
from tina.executors.base import Executor, ExecutorError
from tina.executors.cloudrun import CloudRunExecutor
from tina.executors.local import LocalExecutor

__all__ = ["Executor", "ExecutorError", "LocalExecutor", "CloudRunExecutor", "build"]


def build(config: Config) -> Executor:
    """Instantiate the executor a config selects."""
    if config.executor == "local":
        return LocalExecutor(config_path=config.path, env=config.worker_env)
    if config.executor == "cloudrun":
        return CloudRunExecutor(config.cloudrun_options(), config.path, env=config.worker_env)
    raise ExecutorError(
        f"unknown executor {config.executor!r}",
        fix=f"Set executor to one of: {', '.join(EXECUTORS)}.",
    )
