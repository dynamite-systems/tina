"""Cloud Run executor: one job execution per work item, against the same image.

Requires the optional dependency: `pip install tina-cli[cloudrun]`.
"""

from __future__ import annotations

import itertools
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tina.config import CloudRunOptions
from tina.executors.base import ExecutorError
from tina.log import get_logger
from tina.models import SWEEP_ITEM

log = get_logger(__name__)

#: Cloud Run injects the execution name into every job task's environment.
EXECUTION_ENV = "CLOUD_RUN_EXECUTION"

#: The Admin API sheds load with 503 UNAVAILABLE and fails transiently with 500
#: INTERNAL. One wait per retry, then the error stands. Every other failure is
#: permanent and raises immediately.
API_WAITS = (2.0, 8.0, 20.0)

INSTALL_HINT = (
    "install tina with the extra: `uv add 'tina-cli[cloudrun]'` or "
    "`pip install 'tina-cli[cloudrun]'`"
)


class CloudRunExecutor:
    """Create a Cloud Run job execution with per-item args overrides."""

    name = "cloudrun"

    def __init__(
        self,
        options: CloudRunOptions,
        config_path: Path | str = "tina.toml",
        client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        executions_client: Any = None,
        env: dict[str, str] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        # Required keys are enforced by CloudRunOptions at config load, so a
        # misconfigured job fails before the first query runs, not after.
        self.options = options
        self.config_path = str(config_path)
        self._client = client
        self._sleep = sleep
        self._executions_client = executions_client
        # Set over the job's own environment for each execution; nothing else
        # of the dispatcher's environment reaches the worker.
        self.env = env or {}
        self._now = now
        self._lock = threading.Lock()
        self._client_lock = threading.Lock()
        self._listings: dict[str, _Listing] | None = None

    @property
    def client(self) -> Any:
        with self._client_lock:
            if self._client is None:
                self._client = _jobs_client()
            return self._client

    @property
    def executions_client(self) -> Any:
        with self._client_lock:
            if self._executions_client is None:
                self._executions_client = _run_v2().ExecutionsClient()
            return self._executions_client

    @property
    def job_path(self) -> str:
        """The job with no track substituted — the configured template."""
        return self.options.job_path()

    def enqueue(self, track: str, item_id: str | None = None) -> None:
        run_v2 = _run_v2()
        args = ["run", "--track", track]
        if item_id is not None:
            args += ["--item", item_id]
        args += ["--config", self.config_path]
        job = self.options.job_path(track)
        timeout = self.options.timeout(track)
        request = run_v2.RunJobRequest(
            name=job,
            overrides=run_v2.RunJobRequest.Overrides(
                container_overrides=[
                    run_v2.RunJobRequest.Overrides.ContainerOverride(
                        args=args,
                        env=[run_v2.EnvVar(name=k, value=v) for k, v in self.env.items()],
                    )
                ],
                **({} if timeout is None else {"timeout": timeout}),
            ),
        )
        self._run_job(request, job)
        log.info(
            "worker enqueued",
            extra={"track": track, "item": item_id or "", "job": job},
        )

    def _run_job(self, request: Any, job: str) -> None:
        """Create the execution, retrying while the Admin API fails transiently."""
        with _api_errors("run job", job, self.options.project):
            self._retrying(lambda: self.client.run_job(request=request), job)

    def _retrying[T](self, call: Callable[[], T], job: str) -> T:
        for wait in API_WAITS:
            try:
                return call()
            except Exception as exc:
                if not _is_transient(exc):
                    raise
                log.warning(
                    "cloud run unavailable; retrying",
                    extra={"job": job, "wait_seconds": wait, "code": getattr(exc, "code", None)},
                )
                self._sleep(wait)
        return call()

    def running(self, track: str) -> list[str]:
        """Item ids read back from the args `enqueue` set on live executions.

        Live means no completion time yet. The listing comes back newest
        first and stops at executions created more than `in_flight_window`
        seconds ago; nothing is stored between calls (ADR-016). A worker whose
        args name another track is someone else's business, and an item-less
        one is the sweep marker. Inside `snapshot`, each job is listed once.
        """
        job = self.options.job_path(track)
        return [item for name, item in self._workers(job) if name == track]

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """List each job at most once for the duration of the block.

        One dispatch call over many tracks on a shared job then costs one
        listing, not one per track. The listings are dropped on exit.
        """
        with self._lock:
            self._listings = {}
        try:
            yield
        finally:
            with self._lock:
                self._listings = None

    def _workers(self, job: str) -> list[tuple[str | None, str]]:
        with self._lock:
            listings = self._listings
            listing = None if listings is None else listings.setdefault(job, _Listing())
        if listing is None:
            return self._list(job)
        with listing.lock:
            if listing.error is not None:
                raise listing.error
            if listing.workers is None:
                try:
                    listing.workers = self._list(job)
                except ExecutorError as exc:
                    listing.error = exc
                    raise
            return listing.workers

    def _list(self, job: str) -> list[tuple[str | None, str]]:
        with _api_errors("list executions", job, self.options.project):
            return self._retrying(lambda: self._list_once(job), job)

    def _list_once(self, job: str) -> list[tuple[str | None, str]]:
        cutoff = self._now() - timedelta(seconds=self.options.in_flight_window)
        workers: list[tuple[str | None, str]] = []
        for execution in self.executions_client.list_executions(parent=job):
            created = execution.create_time
            if created is not None and created < cutoff:
                break
            if execution.completion_time:
                continue
            args = _execution_args(execution)
            workers.append(
                (_flag_value(args, "--track"), _flag_value(args, "--item") or SWEEP_ITEM)
            )
        return workers

    def run_url(self) -> str | None:
        """Console URL of the execution this worker is running inside.

        The execution name comes from the environment; project and region
        from the options. Outside a job there is no execution, so None —
        never a URL that 404s. Needs no client and no SDK, which is what
        lets `tina run` build this executor just to ask one question.
        """
        execution = os.environ.get(EXECUTION_ENV)
        if not execution:
            return None
        return (
            "https://console.cloud.google.com/run/jobs/executions/details/"
            f"{self.options.region}/{execution}/logs?project={self.options.project}"
        )


@dataclass
class _Listing:
    lock: threading.Lock = field(default_factory=threading.Lock)
    workers: list[tuple[str | None, str]] | None = None
    error: ExecutorError | None = None


def _execution_args(execution: Any) -> list[str]:
    """The worker argv the execution runs — where `enqueue` put the overrides."""
    containers = execution.template.containers
    return list(containers[0].args) if containers else []


def _flag_value(args: list[str], flag: str) -> str | None:
    """The value following `flag`, as `enqueue` lays argv out."""
    for name, value in itertools.pairwise(args):
        if name == flag:
            return value
    return None


def _is_transient(exc: Exception) -> bool:
    """500 INTERNAL or 503 UNAVAILABLE, matched on the google exception's own
    status attribute so the check needs nothing imported from the optional extra."""
    return getattr(exc, "code", None) in (500, 503)


@contextmanager
def _api_errors(operation: str, job: str, project: str) -> Iterator[None]:
    """Re-raise the SDK's API and credential failures as `ExecutorError`.

    Only the google exception hierarchies are caught, so a bug in Tina still
    surfaces as itself. Retries happen inside, so this sees only the error
    that stands once they are spent.
    """
    api_error, auth_error, no_credentials = _google_errors()
    try:
        yield
    except no_credentials as exc:
        raise ExecutorError(
            f"cloud run could not {operation} for {job}: no usable credentials",
            cause=str(exc),
            fix="Provide Application Default Credentials to the dispatcher.",
        ) from exc
    except auth_error as exc:
        raise ExecutorError(
            f"cloud run could not {operation} for {job}: authentication failed",
            cause=str(exc),
        ) from exc
    except api_error as exc:
        raise ExecutorError(
            f"cloud run could not {operation} for {job}",
            cause=str(exc),
            fix=_fix_for(exc, project),
        ) from exc


def _google_errors() -> tuple[type[Exception], type[Exception], type[Exception]]:
    """The API and authentication exception bases from the optional extra, and
    the one authentication error that means no credentials were found."""
    try:
        # only present with the `cloudrun` extra
        from google.api_core.exceptions import GoogleAPIError
        from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise ExecutorError(
            "the cloudrun executor needs google-cloud-run", fix=INSTALL_HINT
        ) from exc
    return GoogleAPIError, GoogleAuthError, DefaultCredentialsError


def _fix_for(exc: Exception, project: str) -> str:
    """The one action that usually resolves this API failure, or nothing."""
    code = getattr(exc, "code", None)
    if code == 401:
        return "Check the dispatcher's credentials; the Cloud Run API did not accept them."
    if code == 403:
        return (
            "Grant the dispatcher's service account permission to run and list "
            f"Cloud Run jobs in project {project!r} (for example roles/run.developer)."
        )
    if code == 404:
        return "Check project, region and job in [executors.cloudrun], and that the job exists."
    return ""


def _run_v2() -> Any:
    try:
        # only present with the `cloudrun` extra
        from google.cloud import run_v2
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise ExecutorError(
            "the cloudrun executor needs google-cloud-run", fix=INSTALL_HINT
        ) from exc
    return run_v2


def _jobs_client() -> Any:
    return _run_v2().JobsClient()
