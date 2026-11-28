"""Local executor: run each worker as a blocking subprocess, one after another.

Not optional — this is how anyone tries Tina without cloud infrastructure.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

from tina.executors.base import ExecutorError
from tina.log import get_logger

log = get_logger(__name__)


class LocalExecutor:
    """Sequential subprocess fan-out."""

    name = "local"

    def __init__(self, config_path: Path | str, env: dict[str, str] | None = None) -> None:
        self.config_path = Path(config_path)
        # Set over the inherited environment, so an override wins over it.
        self.env = env or {}

    def enqueue(self, track: str, item_id: str | None = None) -> None:
        """Run the worker to completion; raise if it exits nonzero or is killed.

        A nonzero exit is a failure of Tina or the worker itself. An agent
        reporting `failed` exits 0, so it is not an error here.
        """
        command = [sys.executable, "-m", "tina", "run", "--track", track]
        if item_id is not None:
            command += ["--item", item_id]
        command += ["--config", str(self.config_path)]
        log.info("worker starting", extra={"track": track, "item": item_id or ""})
        try:
            env = os.environ | self.env if self.env else None
            completed = subprocess.run(command, check=False, env=env)
        except OSError as exc:
            raise ExecutorError(f"local executor could not start a worker: {exc}") from exc
        log.info(
            "worker finished",
            extra={"track": track, "item": item_id or "", "exit_code": completed.returncode},
        )
        if completed.returncode != 0:
            raise ExecutorError(
                f"local {_worker(track, item_id)} {_exit_reason(completed.returncode)}",
                cause="`tina run` exits nonzero only when Tina or the worker itself failed;"
                " an agent reporting `failed` exits 0",
                fix="Read the worker's error above, fix it, and dispatch again.",
            )

    def run_url(self) -> str | None:
        """None. There is no log console, and inventing a file path would be
        worse than admitting it."""
        return None

    def running(self, track: str) -> list[str]:
        """Empty, honestly: `enqueue` blocks until the worker exits, so none
        can still be in flight by the time dispatch asks."""
        return []


def _worker(track: str, item_id: str | None) -> str:
    if item_id is None:
        return f"sweep worker for track {track}"
    return f"worker for track {track} item {item_id}"


def _exit_reason(returncode: int) -> str:
    """A negative return code is the signal that ended the process (POSIX)."""
    if returncode > 0:
        return f"exited with code {returncode}"
    try:
        name = signal.Signals(-returncode).name
    except ValueError:
        name = str(-returncode)
    return f"was killed by signal {name}"
