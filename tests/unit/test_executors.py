from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core import exceptions as api_exceptions
from google.auth import exceptions as auth_exceptions

from tina import executors
from tina.config import CloudRunOptions, Config, ConfigError, load
from tina.executors.base import ExecutorError
from tina.executors.cloudrun import CloudRunExecutor
from tina.executors.local import LocalExecutor
from tina.models import SWEEP_ITEM


def test_local_executor_spawns_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    LocalExecutor(config_path=Path("/etc/tina.toml")).enqueue("vul", "VUL-1")

    assert calls == [
        [
            sys.executable,
            "-m",
            "tina",
            "run",
            "--track",
            "vul",
            "--item",
            "VUL-1",
            "--config",
            "/etc/tina.toml",
        ]
    ]


def test_local_executor_reports_a_failure_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(command: list[str], **kwargs: Any) -> None:
        raise OSError("too many processes")

    monkeypatch.setattr(subprocess, "run", boom)

    with pytest.raises(ExecutorError, match="could not start a worker"):
        LocalExecutor(config_path=Path("tina.toml")).enqueue("vul", "VUL-1")


@pytest.mark.parametrize(
    ("returncode", "reason"),
    [(1, "exited with code 1"), (17, "exited with code 17"), (-15, "was killed by signal SIGTERM")],
)
def test_local_executor_raises_when_the_worker_fails(
    monkeypatch: pytest.MonkeyPatch, returncode: int, reason: str
) -> None:
    """A nonzero exit is Tina or the worker failing, never an agent outcome."""

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(ExecutorError, match=f"VUL-1 {reason}"):
        LocalExecutor(config_path=Path("tina.toml")).enqueue("vul", "VUL-1")


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ("raise SystemExit(17)", "exited with code 17"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", "was killed by signal SIGTERM"),
    ],
)
def test_local_executor_raises_for_a_real_failed_subprocess(
    monkeypatch: pytest.MonkeyPatch, script: str, reason: str
) -> None:
    real_run = subprocess.run

    def run_script(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return real_run([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(subprocess, "run", run_script)

    with pytest.raises(ExecutorError, match=f"sweep worker for track vul {reason}"):
        LocalExecutor(config_path=Path("tina.toml")).enqueue("vul")


def test_cloudrun_requires_its_options_table(tmp_path: Path) -> None:
    config = Config(path=tmp_path / "tina.toml", harness="pi", executor="cloudrun")

    with pytest.raises(ConfigError, match=r"\[executors.cloudrun\] table"):
        executors.build(config)


def test_cloudrun_job_path() -> None:
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="us-central1", job="tina-worker")
    )

    assert executor.job_path == "projects/p/locations/us-central1/jobs/tina-worker"


def test_build_selects_by_name(tmp_path: Path) -> None:
    config = Config(path=tmp_path / "tina.toml", harness="pi")

    assert isinstance(executors.build(config), LocalExecutor)


def test_build_rejects_an_unknown_executor(tmp_path: Path) -> None:
    config = Config(path=tmp_path / "tina.toml", harness="pi", executor="nomad")

    with pytest.raises(ExecutorError, match="nomad"):
        executors.build(config)


# --- item-less enqueue: how a sweep worker starts -----------------------------


def test_local_executor_spawns_an_item_less_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """No --item pair at all — `tina run` decides what an absent item means."""
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    LocalExecutor(config_path=Path("/etc/tina.toml")).enqueue("reap")

    assert calls == [
        [
            sys.executable,
            "-m",
            "tina",
            "run",
            "--track",
            "reap",
            "--config",
            "/etc/tina.toml",
        ]
    ]


class FakeJobsClient:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    def run_job(self, request: Any) -> None:
        self.requests.append(request)


def test_cloudrun_executor_omits_the_item_from_the_args() -> None:
    client = FakeJobsClient()
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"),
        config_path="/etc/tina.toml",
        client=client,
    )

    executor.enqueue("reap")

    (request,) = client.requests
    args = list(request.overrides.container_overrides[0].args)
    assert args == ["run", "--track", "reap", "--config", "/etc/tina.toml"]


def test_cloudrun_executor_passes_the_item_when_given() -> None:
    client = FakeJobsClient()
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"),
        config_path="/etc/tina.toml",
        client=client,
    )

    executor.enqueue("vul", "VUL-1")

    (request,) = client.requests
    args = list(request.overrides.container_overrides[0].args)
    assert args == ["run", "--track", "vul", "--item", "VUL-1", "--config", "/etc/tina.toml"]


# --- run_url: a deep link to the worker's own logs ---------------------------


def test_local_run_url_is_none() -> None:
    """There is no log console; inventing a file path would be worse."""
    assert LocalExecutor(config_path=Path("tina.toml")).run_url() is None


def test_cloudrun_run_url_is_built_from_the_worker_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "tina-worker-abc12")
    executor = CloudRunExecutor(
        CloudRunOptions(project="acme-prod", region="us-central1", job="tina-worker")
    )

    assert executor.run_url() == (
        "https://console.cloud.google.com/run/jobs/executions/details/"
        "us-central1/tina-worker-abc12/logs?project=acme-prod"
    )


def test_cloudrun_run_url_is_none_outside_a_job() -> None:
    """No execution name, no URL — never a link that 404s. clean_env holds here."""
    executor = CloudRunExecutor(CloudRunOptions(project="p", region="r", job="j"))

    assert executor.run_url() is None


# --- retries: the Admin API fails transiently with 500 and 503 ------------------


TRANSIENT = [
    pytest.param(api_exceptions.ServiceUnavailable, "503", id="503"),
    pytest.param(api_exceptions.InternalServerError, "500", id="500"),
]


class SheddingJobsClient(FakeJobsClient):
    def __init__(self, failures: int, error: type[Exception]) -> None:
        super().__init__()
        self.failures = failures
        self.error = error

    def run_job(self, request: Any) -> None:
        super().run_job(request)
        if len(self.requests) <= self.failures:
            raise self.error("transient")


class SheddingExecutionsClient:
    def __init__(self, failures: int, error: type[Exception]) -> None:
        self.failures = failures
        self.error = error
        self.parents: list[str] = []

    def list_executions(self, parent: str) -> Iterator[FakeExecution]:
        self.parents.append(parent)
        yield FakeExecution(worker_args("vul", "VUL-1"))
        if len(self.parents) <= self.failures:
            raise self.error("transient")


def shedding_executor(
    failures: int, error: type[Exception]
) -> tuple[CloudRunExecutor, list[float]]:
    waits: list[float] = []
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"),
        client=SheddingJobsClient(failures, error),
        executions_client=SheddingExecutionsClient(failures, error),
        sleep=waits.append,
    )
    return executor, waits


@pytest.mark.parametrize(("error", "code"), TRANSIENT)
def test_run_job_is_retried_while_the_api_fails_transiently(
    error: type[Exception], code: str
) -> None:
    executor, waits = shedding_executor(2, error)

    executor.enqueue("vul", "VUL-1")

    assert waits == [2.0, 8.0]
    assert len(executor.client.requests) == 3


@pytest.mark.parametrize(("error", "code"), TRANSIENT)
def test_a_persistently_failing_api_raises_after_the_ladder(
    error: type[Exception], code: str
) -> None:
    executor, waits = shedding_executor(10, error)

    with pytest.raises(ExecutorError) as raised:
        executor.enqueue("vul", "VUL-1")

    assert waits == [2.0, 8.0, 20.0]
    assert len(executor.client.requests) == 4
    assert "projects/p/locations/r/jobs/j" in str(raised.value)
    assert code in raised.value.cause


@pytest.mark.parametrize(("error", "code"), TRANSIENT)
@pytest.mark.parametrize(("failures", "listings"), [(2, 3), (10, 4)], ids=["recovers", "gives-up"])
def test_list_executions_restarts_while_the_api_fails_transiently(
    error: type[Exception], code: str, failures: int, listings: int
) -> None:
    executor, waits = shedding_executor(failures, error)

    if failures < listings:
        assert executor.running("vul") == ["VUL-1"]
    else:
        with pytest.raises(ExecutorError, match="list executions"):
            executor.running("vul")

    assert len(executor.executions_client.parents) == listings
    assert waits == [2.0, 8.0, 20.0][: listings - 1]


def test_other_run_job_errors_are_never_retried() -> None:
    class DenyingJobsClient(FakeJobsClient):
        def run_job(self, request: Any) -> None:
            super().run_job(request)
            raise api_exceptions.PermissionDenied("Permission 'run.jobs.runWithOverrides' denied")

    waits: list[float] = []
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"),
        client=DenyingJobsClient(),
        sleep=waits.append,
    )

    with pytest.raises(ExecutorError) as raised:
        executor.enqueue("vul", "VUL-1")

    assert waits == []
    assert len(executor.client.requests) == 1
    assert "run job" in str(raised.value)
    assert "projects/p/locations/r/jobs/j" in str(raised.value)
    assert "run.jobs.runWithOverrides" in raised.value.cause


def test_a_missing_job_names_the_job_it_looked_for() -> None:
    class MissingJobsClient(FakeJobsClient):
        def run_job(self, request: Any) -> None:
            super().run_job(request)
            raise api_exceptions.NotFound("Resource 'j' of kind 'JOB' was not found")

    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"), client=MissingJobsClient()
    )

    with pytest.raises(ExecutorError) as raised:
        executor.enqueue("vul", "VUL-1")

    assert "projects/p/locations/r/jobs/j" in str(raised.value)
    assert "404" in raised.value.cause
    assert raised.value.fix


def test_missing_credentials_surface_as_an_executor_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_credentials() -> Any:
        raise auth_exceptions.DefaultCredentialsError("Your default credentials were not found.")

    monkeypatch.setattr("tina.executors.cloudrun._jobs_client", no_credentials)
    executor = CloudRunExecutor(CloudRunOptions(project="p", region="r", job="j"))

    with pytest.raises(ExecutorError) as raised:
        executor.enqueue("vul", "VUL-1")

    assert "default credentials" in raised.value.cause


def test_a_failed_execution_listing_surfaces_as_an_executor_error() -> None:
    class DenyingExecutionsClient:
        def list_executions(self, parent: str) -> Iterator[Any]:
            raise api_exceptions.PermissionDenied("Permission 'run.executions.list' denied")

    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"),
        executions_client=DenyingExecutionsClient(),
    )

    with pytest.raises(ExecutorError) as raised:
        executor.running("vul")

    assert "list executions" in str(raised.value)
    assert "projects/p/locations/r/jobs/j" in str(raised.value)
    assert "run.executions.list" in raised.value.cause


def test_a_failure_on_a_later_page_of_executions_is_an_executor_error() -> None:
    def pages() -> Iterator[Any]:
        yield FakeExecution(worker_args("vul", "VUL-1"))
        raise api_exceptions.ServiceUnavailable("UNAVAILABLE")

    class PagingExecutionsClient:
        def list_executions(self, parent: str) -> Iterator[Any]:
            return pages()

    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"),
        executions_client=PagingExecutionsClient(),
    )

    with pytest.raises(ExecutorError, match="list executions"):
        executor.running("vul")


@pytest.mark.parametrize(
    ("error", "hint"),
    [
        (api_exceptions.Unauthenticated("Request had invalid credentials"), "Check the"),
        (api_exceptions.PermissionDenied("Permission 'run.jobs.runWithOverrides' denied"), "Grant"),
    ],
    ids=["401", "403"],
)
def test_a_rejected_call_gets_the_hint_its_status_calls_for(error: Exception, hint: str) -> None:
    class RejectingJobsClient(FakeJobsClient):
        def run_job(self, request: Any) -> None:
            raise error

    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"), client=RejectingJobsClient()
    )

    with pytest.raises(ExecutorError) as raised:
        executor.enqueue("vul", "VUL-1")

    assert raised.value.fix.startswith(hint)


def test_a_token_refresh_failure_is_not_reported_as_missing_credentials() -> None:
    class RefreshFailingJobsClient(FakeJobsClient):
        def run_job(self, request: Any) -> None:
            raise auth_exceptions.TransportError("token endpoint unreachable")

    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"), client=RefreshFailingJobsClient()
    )

    with pytest.raises(ExecutorError) as raised:
        executor.enqueue("vul", "VUL-1")

    assert "authentication failed" in str(raised.value)
    assert "token endpoint unreachable" in raised.value.cause
    assert "Application Default Credentials" not in raised.value.fix


def test_a_programming_error_is_not_disguised_as_an_api_failure() -> None:
    class BrokenJobsClient(FakeJobsClient):
        def run_job(self, request: Any) -> None:
            raise TypeError("unexpected keyword")

    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="j"), client=BrokenJobsClient()
    )

    with pytest.raises(TypeError):
        executor.enqueue("vul", "VUL-1")


# --- running: the workers still in flight, read back from the executor --------


def test_local_running_is_empty_honestly() -> None:
    """Workers are synchronous subprocesses; none can be in flight during dispatch."""
    assert LocalExecutor(config_path=Path("tina.toml")).running("vul") == []


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class FakeExecution:
    """An execution as `running` reads it: args on the template, a completion time."""

    def __init__(self, args: list[str], done: bool = False, age: timedelta | None = None) -> None:
        self.completion_time = "2026-08-27T12:00:00Z" if done else None
        self.create_time = None if age is None else NOW - age
        self.template = SimpleNamespace(containers=[SimpleNamespace(args=args)])


class FakeExecutionsClient:
    def __init__(self, executions: list[FakeExecution]) -> None:
        self.executions = executions
        self.parents: list[str] = []

    def list_executions(self, parent: str) -> Iterator[FakeExecution]:
        self.parents.append(parent)
        return iter(self.executions)


def worker_args(track: str, item: str | None) -> list[str]:
    args = ["run", "--track", track]
    if item is not None:
        args += ["--item", item]
    return [*args, "--config", "/etc/tina.toml"]


def running_executor(
    executions: list[FakeExecution], job: str = "j", window: int = 86400
) -> CloudRunExecutor:
    return CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job=job, in_flight_window=window),
        executions_client=FakeExecutionsClient(executions),
        now=lambda: NOW,
    )


def test_cloudrun_running_reads_item_ids_from_live_executions() -> None:
    executor = running_executor(
        [
            FakeExecution(worker_args("vul", "VUL-1")),
            FakeExecution(worker_args("vul", "VUL-2"), done=True),
            FakeExecution(worker_args("bug", "77")),
            FakeExecution(worker_args("vul", "VUL-3")),
        ]
    )

    assert executor.running("vul") == ["VUL-1", "VUL-3"]
    assert executor.executions_client.parents == ["projects/p/locations/r/jobs/j"]


def test_cloudrun_running_names_an_item_less_worker_with_the_sweep_marker() -> None:
    executor = running_executor([FakeExecution(worker_args("reap", None))])

    assert executor.running("reap") == [SWEEP_ITEM]


@pytest.mark.parametrize(
    ("window", "counted"),
    [(3600 * 4, []), (86400, ["VUL-deep"])],
    ids=["older-than-window", "inside-window"],
)
def test_cloudrun_running_stops_paging_at_the_window(window: int, counted: list[str]) -> None:
    newer = [
        FakeExecution(worker_args("bug", f"{n}"), done=True, age=timedelta(minutes=n))
        for n in range(250)
    ]
    live = FakeExecution(worker_args("vul", "VUL-deep"), age=timedelta(minutes=250))
    older = [
        FakeExecution(worker_args("bug", f"{n}"), done=True, age=timedelta(minutes=n))
        for n in range(251, 300)
    ]
    executor = running_executor([*newer, live, *older], window=window)

    assert executor.running("vul") == counted


def test_cloudrun_running_reads_nothing_past_the_window() -> None:
    def pages() -> Iterator[FakeExecution]:
        yield FakeExecution(worker_args("vul", "VUL-1"), age=timedelta(minutes=1))
        yield FakeExecution(worker_args("vul", "VUL-old"), age=timedelta(hours=2))
        raise AssertionError("paged past the window")

    executor = running_executor([], window=3600)
    executor.executions_client.list_executions = lambda parent: pages()

    assert executor.running("vul") == ["VUL-1"]


def test_cloudrun_snapshot_lists_a_failing_job_once() -> None:
    class Denying(FakeExecutionsClient):
        def list_executions(self, parent: str) -> Iterator[FakeExecution]:
            self.parents.append(parent)
            raise api_exceptions.PermissionDenied("nope")

    executor = running_executor([])
    executor._executions_client = Denying([])

    with executor.snapshot():
        for track in ("vul", "bug"):
            with pytest.raises(ExecutorError):
                executor.running(track)

    assert executor.executions_client.parents == ["projects/p/locations/r/jobs/j"]


def test_cloudrun_snapshot_lists_each_job_once_across_tracks() -> None:
    executor = running_executor(
        [
            FakeExecution(worker_args("vul", "VUL-1")),
            FakeExecution(worker_args("bug", "77")),
            FakeExecution(worker_args("reap", None)),
        ]
    )

    with executor.snapshot():
        results: dict[str, list[str]] = {}
        threads = [
            threading.Thread(target=lambda t=t: results.__setitem__(t, executor.running(t)))
            for t in ("vul", "bug", "reap", "idle")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert results == {"vul": ["VUL-1"], "bug": ["77"], "reap": [SWEEP_ITEM], "idle": []}
    assert executor.executions_client.parents == ["projects/p/locations/r/jobs/j"]


def test_cloudrun_running_lists_again_outside_a_snapshot() -> None:
    executor = running_executor([FakeExecution(worker_args("vul", "VUL-1"))])

    with executor.snapshot():
        executor.running("vul")
        executor.running("bug")
    executor.running("vul")

    assert len(executor.executions_client.parents) == 2


def test_cloudrun_snapshot_lists_each_distinct_job() -> None:
    executor = running_executor([FakeExecution(worker_args("vul", "VUL-1"))], job="w-{track}")

    with executor.snapshot():
        executor.running("vul")
        executor.running("bug")
        executor.running("vul")

    assert executor.executions_client.parents == [
        "projects/p/locations/r/jobs/w-vul",
        "projects/p/locations/r/jobs/w-bug",
    ]


# --- one job per track ------------------------------------------------------------


def test_cloudrun_enqueue_substitutes_the_track_into_the_job_name() -> None:
    client = FakeJobsClient()
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="factory-{track}"),
        config_path="/etc/tina.toml",
        client=client,
    )

    executor.enqueue("vul", "VUL-1")

    (request,) = client.requests
    assert request.name == "projects/p/locations/r/jobs/factory-vul"


def test_cloudrun_running_lists_the_tracks_own_job() -> None:
    executions = FakeExecutionsClient([FakeExecution(worker_args("vul", "VUL-1"))])
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="factory-{track}"),
        executions_client=executions,
    )

    assert executor.running("vul") == ["VUL-1"]
    assert executions.parents == ["projects/p/locations/r/jobs/factory-vul"]


@pytest.mark.parametrize(
    ("track", "job", "timeout"),
    [
        ("vul", "worker-large", timedelta(hours=3)),
        ("bug", "worker-standard", None),
    ],
    ids=["mapped", "default"],
)
def test_cloudrun_enqueues_on_the_mapped_job_with_its_timeout(
    track: str, job: str, timeout: timedelta | None
) -> None:
    client = FakeJobsClient()
    executions = FakeExecutionsClient([FakeExecution(worker_args(track, "1"))])
    executor = CloudRunExecutor(
        CloudRunOptions(
            project="p",
            region="r",
            job="worker-standard",
            jobs={"vul": "worker-large"},
            timeouts={"vul": 10800},
        ),
        client=client,
        executions_client=executions,
    )

    executor.enqueue(track, "1")

    (request,) = client.requests
    assert request.name == f"projects/p/locations/r/jobs/{job}"
    assert ("timeout" in request.overrides) == (timeout is not None)
    assert request.overrides.timeout == (timeout or timedelta(0))
    assert executor.running(track) == ["1"]
    assert executions.parents == [f"projects/p/locations/r/jobs/{job}"]


# --- effective path overrides reach the worker ------------------------------


def overridden(tmp_path: Path, executor: str) -> Config:
    path = tmp_path / "tina.toml"
    path.write_text(
        f'harness = "pi"\nexecutor = "{executor}"\n'
        'tracks_dir = "file-tracks"\nartifacts_dir = "file-artifacts"\n'
        '[harnesses.pi]\ncommand = ["pi", "{prompt_file}"]\n'
        '[executors.cloudrun]\nproject = "p"\nregion = "r"\njob = "j"\n'
    )
    return load(
        path, tracks_dir="lib-tracks", artifacts_dir="lib-artifacts", control="lib-control.toml"
    )


def test_local_worker_env_carries_the_library_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the inherited environment, which still reaches the worker otherwise.
    The control file is dispatcher-only and never forwarded."""
    monkeypatch.setenv("TINA_TRACKS_DIR", "env-tracks")
    monkeypatch.setenv("UNRELATED", "kept")
    envs: list[dict[str, str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        envs.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    executors.build(overridden(tmp_path, "local")).enqueue("reap")

    (env,) = envs
    assert env["TINA_TRACKS_DIR"] == "lib-tracks"
    assert env["TINA_ARTIFACTS_DIR"] == "lib-artifacts"
    assert env["UNRELATED"] == "kept"
    assert "TINA_CONTROL" not in env


def test_local_worker_inherits_the_environment_without_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TINA_TRACKS_DIR", "env-tracks")
    envs: list[dict[str, str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        envs.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    config = overridden(tmp_path, "local")

    executors.build(load(config.path)).enqueue("reap")

    assert envs == [None], "the worker inherits the environment as it is"


def test_cloudrun_worker_env_carries_only_the_library_overrides(tmp_path: Path) -> None:
    """The job's own environment stays in charge of anything not overridden."""
    client = FakeJobsClient()
    executor = executors.build(overridden(tmp_path, "cloudrun"))
    assert isinstance(executor, CloudRunExecutor)
    executor._client = client

    executor.enqueue("reap")

    (request,) = client.requests
    env = {var.name: var.value for var in request.overrides.container_overrides[0].env}
    assert env == {"TINA_TRACKS_DIR": "lib-tracks", "TINA_ARTIFACTS_DIR": "lib-artifacts"}


def test_cloudrun_worker_env_is_untouched_without_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dispatcher's own path variables are not library overrides; the job's
    environment decides those."""
    monkeypatch.setenv("TINA_TRACKS_DIR", "env-tracks")
    monkeypatch.setenv("TINA_ARTIFACTS_DIR", "env-artifacts")
    client = FakeJobsClient()
    executor = executors.build(load(overridden(tmp_path, "cloudrun").path))
    assert isinstance(executor, CloudRunExecutor)
    executor._client = client

    executor.enqueue("reap")

    (request,) = client.requests
    assert list(request.overrides.container_overrides[0].env) == []
