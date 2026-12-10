from __future__ import annotations

import importlib
import importlib.metadata
import io
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from google.api_core import exceptions as api_exceptions
from typer.testing import CliRunner

import tina
from tina import cli, config, control, executors, harness, log, sources, verify
from tina.config import CloudRunOptions, Config, TrackConfig
from tina.credentials import CredentialError
from tina.errors import TinaError
from tina.executors.cloudrun import CloudRunExecutor
from tina.models import OutcomeReport, OutcomeStatus, WorkItem
from tina.sources.base import ClaimPrognosis, Matches, Source
from tina.sources.github import GitHubSource

# The one URL the stubbed verifier considers real.
GOOD_ARTIFACT = "https://example.test/pr/1"
MISSING_ARTIFACT = "https://example.test/pr/999"

# The verifier before `offline_verify` swaps it, for tests that bring a client.
real_verify = verify.verify

runner = CliRunner()

CONFIG = """
harness = "fake"
tracks_dir = "tracks"

[harnesses.fake]
command = ["{python}", "{script}", "{{prompt_file}}", "{{outcome_dir}}"]

[vul]
source = "jira"
query = "project = VUL"
track = "remediate"
result = "github:pr"
"""

# A fake agent: reads the prompt, writes the outcome it was told to write.
AGENT = """\
import pathlib, sys
prompt = pathlib.Path(sys.argv[1]).read_text()
outcome = pathlib.Path(__file__).with_name("outcome_to_write.json").read_text()
assert "Remediate the vulnerability" in prompt, "track skill missing from prompt"
assert "VUL-1" in prompt, "work item missing from prompt"
pathlib.Path(sys.argv[2], "outcome.json").write_text(outcome)
"""


class FakeSource:
    """Stands in for a tracker. Records what the CLI asked it to do."""

    def __init__(
        self,
        items: list[WorkItem],
        claimable: bool = True,
        holder: str = "",
        held: list[WorkItem] | None = None,
        matching: bool = True,
    ) -> None:
        self.items = items
        self.claimable = claimable
        self.holder = holder
        self.held = list(held or [])
        self.matching = matching
        self.claims: list[str] = []
        self.annotations: list[tuple[str, str]] = []
        self.blocked: list[str] = []
        self.rechecked: list[tuple[str, str]] = []

    def query(self, q: str) -> list[WorkItem]:
        self.queried = q
        return self.items

    def matches(self, item_id: str, q: str) -> bool:
        self.rechecked.append((item_id, q))
        return self.matching

    def get(self, item_id: str) -> WorkItem:
        return next(item for item in self.items if item.id == item_id)

    def claim(self, item: WorkItem) -> bool:
        self.claims.append(item.id)
        return self.claimable

    def claim_prognosis(self, item: WorkItem) -> ClaimPrognosis:
        return ClaimPrognosis(would_claim=self.claimable, holder=self.holder)

    def claimed(self, q: str) -> list[WorkItem]:
        self.claimed_query = q
        return list(self.held)

    def annotate(self, item: WorkItem, comment: str) -> None:
        self.annotations.append((item.id, comment))

    def block(self, item: WorkItem) -> None:
        self.blocked.append(item.id)

    def login(self) -> str:
        return "fake-bot"


class NoClaimSource(FakeSource):
    """A tracker that fails the test if the claim it must not make is made.

    The guarantee is the absence of the call, not a branch someone read.
    """

    def claim(self, item: WorkItem) -> bool:
        raise AssertionError("this command must never claim")


class FakeExecutor:
    def __init__(self, in_flight: list[str] | None = None) -> None:
        self.enqueued: list[tuple[str, str | None]] = []
        self.url: str | None = None
        self.in_flight = list(in_flight or [])

    def enqueue(self, track: str, item_id: str | None = None) -> None:
        self.enqueued.append((track, item_id))

    def run_url(self) -> str | None:
        return self.url

    def running(self, track: str) -> list[str]:
        return list(self.in_flight)


@pytest.fixture
def records() -> Iterator[io.StringIO]:
    """The JSON log lines the entrypoint functions emit, collected in memory.

    The typer commands call `log.configure()` themselves; `dispatch_track`
    and `run_item` do not, so tests that skip the command layer install the same
    formatter here.
    """
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(log.JSONFormatter())
    root = logging.getLogger()
    previous, previous_level = root.handlers[:], root.level
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    yield stream
    root.handlers, root.level = previous, previous_level


@pytest.fixture(autouse=True)
def offline_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real verifier over a mock transport instead of the network."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if str(request.url) == GOOD_ARTIFACT else 404)

    real = verify.verify

    def offline(
        report: OutcomeReport, client: httpx.Client | None = None, check=None
    ) -> OutcomeReport:
        return real(report, httpx.Client(transport=httpx.MockTransport(handler)), check=check)

    monkeypatch.setattr(verify, "verify", offline)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A config, a track skill, and a fake harness on disk."""
    script = tmp_path / "agent.py"
    script.write_text(AGENT)
    (script.parent / "outcome_to_write.json").write_text(
        json.dumps({"outcome": "no_action_needed", "details": "nothing to do"})
    )

    track = tmp_path / "tracks" / "remediate"
    track.mkdir(parents=True)
    (track / "SKILL.md").write_text("# Remediate the vulnerability\n")

    path = tmp_path / "tina.toml"
    path.write_text(CONFIG.format(python=sys.executable, script=script))
    return path


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeSource, FakeExecutor]:
    """Point the adapter factories at fakes, so the real argv path can be driven."""
    source = FakeSource(items("VUL-1", "VUL-2", "VUL-3"))
    executor = FakeExecutor()
    monkeypatch.setattr(sources, "build", lambda track, client=None, **kw: source)
    monkeypatch.setattr(executors, "build", lambda config: executor)
    return source, executor


def wire(monkeypatch: pytest.MonkeyPatch, source: FakeSource) -> FakeSource:
    """Point `sources.build` at one specific fake, and hand it back."""
    monkeypatch.setattr(sources, "build", lambda track, client=None, **kw: source)
    return source


def outcome_written(project: Path, payload: dict[str, Any]) -> None:
    (project.parent / "outcome_to_write.json").write_text(json.dumps(payload))


def last_record(output: str) -> dict[str, Any]:
    """The final JSON line: the RunRecord, or the error that stopped the run."""
    lines = [line for line in output.splitlines() if line.startswith("{")]
    assert lines, "expected at least one JSON log line"
    return json.loads(lines[-1])


def json_lines(output: str) -> list[dict[str, Any]]:
    """Every JSON log line, in order. stdout is one object per line."""
    return [json.loads(line) for line in output.splitlines() if line.startswith("{")]


def items(*ids: str) -> list[WorkItem]:
    return [WorkItem(id=item_id, source="jira", title=item_id) for item_id in ids]


# --- the command layer: argv, defaults, exit codes -------------------------


def plain(output: str) -> str:
    """CLI output with rich's ANSI styling stripped.

    CI sets `GITHUB_ACTIONS`, which rich reads as "this is a terminal", so help
    text comes back styled there but not locally. Rich emits an option name as
    two adjacent spans — `--version` renders as
    `\\x1b[1;36m-\\x1b[0m\\x1b[1;36m-version\\x1b[0m` — so the flag is not a
    substring of the raw output. Strip the escapes before asserting on it.
    """
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


def test_help_lists_the_commands() -> None:
    result = runner.invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    assert "dispatch" in plain(result.output)
    assert "run" in plain(result.output)
    assert "status" in plain(result.output)


def test_help_lists_the_version_flag() -> None:
    result = runner.invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    assert "--version" in plain(result.output)


def test_no_arguments_still_prints_help() -> None:
    """`no_args_is_help=True` survives the new callback."""
    result = runner.invoke(cli.app, [])

    assert "dispatch" in plain(result.output)
    assert "run" in plain(result.output)
    assert "status" in plain(result.output)


def test_version_prints_the_package_version() -> None:
    result = runner.invoke(cli.app, ["--version"])

    assert result.exit_code == 0
    assert result.output == f"tina {tina.__version__}\n"


def test_version_needs_no_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The flag is eager: no tina.toml, no config load, still exit 0."""
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(cli.app, ["--version"])

    assert result.exit_code == 0
    assert result.output == f"tina {tina.__version__}\n"


def test_version_falls_back_when_the_distribution_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading `tina.__version__` at call time keeps the fallback visible."""

    def not_found(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", not_found)
    try:
        importlib.reload(tina)
        result = runner.invoke(cli.app, ["--version"])

        assert result.exit_code == 0
        assert result.output == f"tina {tina.FALLBACK_VERSION}\n"
    finally:
        monkeypatch.undo()
        importlib.reload(tina)


def test_dispatch_defaults_to_one_worker_and_tina_toml(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    _, executor = wired

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0
    assert executor.enqueued == [("vul", "VUL-1")], "--limit defaults to 1"


def test_config_defaults_to_tina_toml_in_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul"])

    assert result.exit_code == 1
    assert "tina.toml" in last_record(result.output)["message"]


def test_limit_is_passed_through(project: Path, wired: tuple[FakeSource, FakeExecutor]) -> None:
    _, executor = wired

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--limit", "2", "--config", str(project)]
    )

    assert result.exit_code == 0
    assert executor.enqueued == [("vul", "VUL-1"), ("vul", "VUL-2")]


def test_run_exits_zero_when_the_agent_reports_failed(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """The outcome is data, not a process failure."""
    outcome_written(project, {"outcome": "failed", "details": "no credentials for the repo"})

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )

    assert result.exit_code == 0
    assert last_record(result.output)["effective_status"] == OutcomeStatus.FAILED


def test_harness_output_stays_off_tinas_stdout(
    project: Path, wired: tuple[FakeSource, FakeExecutor], capfd: pytest.CaptureFixture[str]
) -> None:
    """A harness with no retry rules still keeps its prose off the JSON stream."""
    script = project.parent / "agent.py"
    script.write_text("print('HARNESS NON JSON', flush=True)\n" + AGENT)

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )

    out, err = capfd.readouterr()
    assert result.exit_code == 0
    assert "HARNESS NON JSON" in err
    assert "HARNESS NON JSON" not in out + result.stdout, "stdout is Tina's JSON records"
    lines = result.stdout.splitlines()
    assert lines
    assert all(isinstance(json.loads(line), dict) for line in lines)


def test_a_queue_run_without_an_item_is_refused(project: Path) -> None:
    """--item is required exactly when the track has a queue to take it from."""
    result = runner.invoke(cli.app, ["run", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 1
    message = last_record(result.stdout)["message"]
    assert "'vul'" in message
    assert "--item" in message


def test_reports_a_bad_config() -> None:
    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", "/nonexistent/tina.toml"]
    )

    assert result.exit_code == 1
    assert "not found" in last_record(result.output)["message"]


def test_reports_an_unknown_track(project: Path) -> None:
    result = runner.invoke(
        cli.app, ["run", "--track", "bug", "--item", "1", "--config", str(project)]
    )

    assert result.exit_code == 1
    assert "no track named 'bug'" in last_record(result.output)["message"]


# --- disabled tracks: refuse loudly, never silently no-op --------------------


@pytest.fixture
def disabled(project: Path) -> Path:
    """The project config with its one track switched off."""
    project.write_text(project.read_text() + "\nenabled = false\n")
    return project


def test_dispatch_refuses_a_disabled_track(disabled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A silent no-op would look identical to an empty backlog."""
    source, executor = NoQuerySource(items("VUL-1")), FakeExecutor()
    monkeypatch.setattr(sources, "build", lambda track, client=None, **kw: source)
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(disabled)])

    assert result.exit_code == 1
    assert executor.enqueued == []
    message = last_record(result.stdout)["message"]
    assert "'vul'" in message
    assert "disabled" in message
    assert "enabled = true" in plain(result.stderr)


def test_run_refuses_a_disabled_track(disabled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = wire(monkeypatch, NoClaimSource(items("VUL-1")))

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(disabled)]
    )

    assert result.exit_code == 1
    assert source.claims == []
    message = last_record(result.stdout)["message"]
    assert "'vul'" in message
    assert "disabled" in message


def test_a_dry_run_of_a_disabled_track_also_refuses(
    disabled: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview of a track that cannot run would only mislead."""
    wire(monkeypatch, NoQuerySource(items("VUL-1")))

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(disabled), "--dry-run"]
    )

    assert result.exit_code == 1
    assert "disabled" in last_record(result.stdout)["message"]


# --- both halves of the stdout/stderr boundary ------------------------------


def test_a_toml_typo_reports_on_both_streams(tmp_path: Path) -> None:
    """The JSON error line still parses off stdout; the fix block lands on stderr."""
    path = tmp_path / "tina.toml"
    path.write_text('harness = "pi"\n\n[harness.pi]\ncommand = ["pi"]\n')

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(path)])

    assert result.exit_code == 1
    assert "invalid TOML" in last_record(result.stdout)["message"]
    stderr = plain(result.stderr)
    assert "✗ " in stderr
    assert "Fix:   harness/executor select an adapter by name" in stderr
    assert "[harnesses.<name>]" in stderr


def test_a_missing_env_var_reports_on_both_streams(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `wired` fixture here, so the real source is built and require_env fires."""
    for name in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 1
    assert "JIRA_BASE_URL" in last_record(result.stdout)["message"]
    assert "Fix:   Set JIRA_BASE_URL in the worker environment." in plain(result.stderr)


# --- the orchestration layer -----------------------------------------------


def test_dispatch_enqueues_up_to_the_limit(project: Path) -> None:
    source = FakeSource(items("VUL-1", "VUL-2", "VUL-3"))
    executor = FakeExecutor()

    cli.dispatch_track(config.load(project), "vul", 2, source=source, executor=executor)

    assert source.queried == "project = VUL"
    assert executor.enqueued == [("vul", "VUL-1"), ("vul", "VUL-2")]
    assert source.claims == [], "the dispatcher never claims — workers do"


def test_dispatch_fails_when_a_local_worker_exits_nonzero(
    project: Path, records: io.StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that died is not reported as enqueued, and dispatch stops there."""
    spawned: list[list[str]] = []
    real_run = subprocess.run

    def worker_exits_17(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        spawned.append(command)
        return real_run([sys.executable, "-c", "raise SystemExit(17)"], **kwargs)

    monkeypatch.setattr(executors.local.subprocess, "run", worker_exits_17)
    source = FakeSource(items("VUL-1", "VUL-2"))
    executor = executors.LocalExecutor(project / "tina.toml")

    with pytest.raises(executors.ExecutorError, match="item VUL-1 exited with code 17"):
        cli.dispatch_track(config.load(project), "vul", 2, source=source, executor=executor)

    messages = [line["message"] for line in json_lines(records.getvalue())]
    assert "worker finished" in messages
    assert "enqueued" not in messages
    assert len(spawned) == 1


def test_dispatch_with_no_matches_enqueues_nothing(project: Path) -> None:
    executor = FakeExecutor()

    cli.dispatch_track(config.load(project), "vul", 5, source=FakeSource([]), executor=executor)

    assert executor.enqueued == []


# --- the in-flight budget: live workers count against the limit ---------------


def test_in_flight_workers_shrink_the_budget(project: Path, records: io.StringIO) -> None:
    """Two of three slots are spoken for by workers a previous cycle launched."""
    source = FakeSource(items("VUL-1", "VUL-2", "VUL-3"))
    executor = FakeExecutor(in_flight=["VUL-8", "VUL-9"])

    cli.dispatch_track(config.load(project), "vul", 3, source=source, executor=executor)

    assert executor.enqueued == [("vul", "VUL-1")]
    record = next(
        line for line in json_lines(records.getvalue()) if line["message"] == "dispatching"
    )
    assert record["in_flight"] == 2
    assert record["budget"] == 1


def test_an_in_flight_item_is_skipped_and_named(project: Path, records: io.StringIO) -> None:
    """The dedupe that claim = "none" tracks need: never a second worker per item."""
    source = FakeSource(items("VUL-1", "VUL-2", "VUL-3"))
    executor = FakeExecutor(in_flight=["VUL-2"])

    cli.dispatch_track(config.load(project), "vul", 3, source=source, executor=executor)

    assert executor.enqueued == [("vul", "VUL-1"), ("vul", "VUL-3")]
    skipped = [
        line for line in json_lines(records.getvalue()) if line["message"] == "already in flight"
    ]
    assert [line["item"] for line in skipped] == ["VUL-2"]


def test_dispatch_reaches_past_a_first_page_that_is_all_in_flight(
    project: Path, records: io.StringIO
) -> None:
    """The real adapter over a two-page search: page one's 100 issues all have
    workers, so the 50 free slots of a 150 ceiling must come from page two."""

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        numbers = range(1, 101) if page == 1 else range(101, 201)
        headers = {"Link": '<https://api.github.com/search/issues?page=2>; rel="next"'}
        return httpx.Response(
            200,
            headers=headers if page == 1 else {},
            json={
                "total_count": 200,
                "items": [
                    {"number": n, "repository_url": "https://api.github.com/repos/acme/api"}
                    for n in numbers
                ],
            },
        )

    source = sources.GitHubSource(
        repo="acme/api",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        bot_login="tina[bot]",
    )
    executor = FakeExecutor(in_flight=[f"acme/api#{n}" for n in range(1, 101)])

    cli.dispatch_track(config.load(project), "vul", 150, source=source, executor=executor)

    assert executor.enqueued == [("vul", f"acme/api#{n}") for n in range(101, 151)]
    record = next(
        line for line in json_lines(records.getvalue()) if line["message"] == "dispatching"
    )
    assert (record["budget"], record["matched"]) == (50, 200)


def test_a_spent_budget_enqueues_nothing(project: Path, records: io.StringIO) -> None:
    """In-flight at or above the limit floors the budget at zero, never below."""
    source = FakeSource(items("VUL-1"))
    executor = FakeExecutor(in_flight=["VUL-8", "VUL-9", "VUL-10"])

    cli.dispatch_track(config.load(project), "vul", 2, source=source, executor=executor)

    assert executor.enqueued == []
    record = next(
        line for line in json_lines(records.getvalue()) if line["message"] == "dispatching"
    )
    assert record["in_flight"] == 3
    assert record["budget"] == 0


def test_the_budget_starts_from_the_effective_limit(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """max(0, min(--limit, policy) − in flight): the throttle applies first."""
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 2")
    source = FakeSource(items("VUL-1", "VUL-2", "VUL-3"))
    executor = FakeExecutor(in_flight=["VUL-9"])

    cli.dispatch_track(config.load(project), "vul", 5, source=source, executor=executor)

    assert executor.enqueued == [("vul", "VUL-1")]


def test_a_dry_run_reports_the_in_flight_count_it_assumed(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """A dry run builds no executor, so it assumes zero and records that."""
    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--dry-run"]
    )
    record = next(line for line in json_lines(result.stdout) if line["message"] == "dispatching")

    assert result.exit_code == 0
    assert record["in_flight"] == 0


def test_a_cloudrun_dry_run_says_it_assumed_zero_in_flight(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Counting cloudrun workers is an API call a dry run never makes — say so."""
    text = project.read_text().replace(
        'harness = "fake"', 'harness = "fake"\nexecutor = "cloudrun"'
    )
    project.write_text(text + '\n[executors.cloudrun]\nproject = "p"\nregion = "r"\njob = "j"\n')

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--dry-run"]
    )

    assert result.exit_code == 0
    assert "Would assume 0 workers in flight" in plain(result.stderr)


class FailingJobsClient:
    """A Cloud Run jobs client whose every `run_job` raises the SDK's own error."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def run_job(self, request: Any) -> None:
        self.calls += 1
        raise self.error


class NoExecutionsClient:
    def list_executions(self, parent: str) -> Iterator[Any]:
        return iter([])


@pytest.mark.parametrize(
    ("error", "calls", "cause"),
    [
        (
            api_exceptions.PermissionDenied("Permission 'run.jobs.runWithOverrides' denied"),
            1,
            "run.jobs.runWithOverrides",
        ),
        (api_exceptions.NotFound("Resource 'j' of kind 'JOB' was not found"), 1, "404"),
        (api_exceptions.ServiceUnavailable("UNAVAILABLE"), 4, "503"),
    ],
    ids=["permission-denied", "missing-job", "unavailable-after-retries"],
)
def test_a_cloud_run_api_failure_is_reported_at_the_error_boundary(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    calls: int,
    cause: str,
) -> None:
    """An SDK exception from enqueue exits 1 with the JSON record and the stderr block."""
    wire(monkeypatch, FakeSource(items("VUL-1")))
    client = FailingJobsClient(error)
    executor = executors.CloudRunExecutor(
        config.CloudRunOptions(project="p", region="r", job="j"),
        client=client,
        sleep=lambda seconds: None,
        executions_client=NoExecutionsClient(),
    )
    monkeypatch.setattr(executors, "build", lambda cfg: executor)

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert client.calls == calls
    record = last_record(result.stdout)
    assert record["level"] == "error"
    assert record["command"] == "dispatch"
    assert "projects/p/locations/r/jobs/j" in record["message"]
    stderr = plain(result.stderr)
    assert "✗ " in stderr
    assert "projects/p/locations/r/jobs/j" in stderr
    assert cause in stderr


def test_a_local_dry_run_keeps_quiet_about_in_flight(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Local workers are synchronous; zero is exact, not assumed, so no caveat."""
    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--dry-run"]
    )

    assert "in flight" not in plain(result.stderr)


# --- dry run: everything a dispatch does except the last step ---------------


def test_a_dry_run_enqueues_nothing(project: Path, wired: tuple[FakeSource, FakeExecutor]) -> None:
    """The query ran; the enqueue did not. Driven through the real argv path."""
    source, executor = wired

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--dry-run"]
    )

    assert result.exit_code == 0
    assert source.queried == "project = VUL"
    assert executor.enqueued == []
    assert source.claims == [], "the dispatcher never claims — workers do"


def test_a_dry_run_builds_no_executor(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No LocalExecutor subprocess, no Cloud Run client — nothing constructed at all.

    Asserted with a spy rather than by reading the code: `build()` is where every
    executor side effect begins, so a build that never happens is the guarantee.
    """

    def fail(cfg: config.Config) -> executors.Executor:
        raise AssertionError("executors.build must not be called for a dry run")

    monkeypatch.setattr(executors, "build", fail)

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--dry-run"]
    )

    assert result.exception is None
    assert result.exit_code == 0


def test_a_dry_run_respects_the_limit(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """--limit 2 against three items previews two."""
    result = runner.invoke(
        cli.app,
        ["dispatch", "--track", "vul", "--limit", "2", "--config", str(project), "--dry-run"],
    )

    previewed = [
        line["item"] for line in json_lines(result.stdout) if line["message"] == "would enqueue"
    ]
    assert result.exit_code == 0
    assert previewed == ["VUL-1", "VUL-2"]


def test_a_dry_run_with_no_matches_exits_zero(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero matches is a valid preview, not an error."""
    source, executor = FakeSource([]), FakeExecutor()
    monkeypatch.setattr(sources, "build", lambda track, client=None, **kw: source)
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(
        cli.app,
        ["dispatch", "--track", "vul", "--limit", "5", "--config", str(project), "--dry-run"],
    )

    lines = json_lines(result.stdout)
    assert result.exit_code == 0
    assert executor.enqueued == []
    assert [line["message"] for line in lines] == ["dispatching"]
    assert lines[0]["matched"] == 0
    assert lines[0]["dry_run"] is True
    assert "0 items matched (limit 5)." in plain(result.stderr)


@pytest.mark.parametrize(("limit", "previewed"), [("2", ["VUL-1", "VUL-2"]), ("0", [])])
def test_a_dry_run_reports_every_match_but_previews_only_the_limit(
    project: Path,
    wired: tuple[FakeSource, FakeExecutor],
    limit: str,
    previewed: list[str],
) -> None:
    """`matched` means what a real dispatch means by it; the limit bounds only the launches."""
    result = runner.invoke(
        cli.app,
        ["dispatch", "--track", "vul", "--limit", limit, "--config", str(project), "--dry-run"],
    )
    lines = json_lines(result.stdout)

    assert result.exit_code == 0
    assert [line["item"] for line in lines if line["message"] == "would enqueue"] == previewed
    assert lines[0]["matched"] == 3
    assert lines[0]["in_flight"] == 0, "the dry-run in-flight assumption is unchanged"
    assert f"3 items matched (limit {limit})." in plain(result.stderr)


def test_the_would_enqueue_line_keeps_the_enqueued_schema(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Same fields as `enqueued`, plus the marker; a different message on purpose."""
    argv = ["dispatch", "--track", "vul", "--config", str(project)]
    real = json_lines(runner.invoke(cli.app, argv).stdout)
    preview = json_lines(runner.invoke(cli.app, [*argv, "--dry-run"]).stdout)

    enqueued = next(line for line in real if line["message"] == "enqueued")
    would = next(line for line in preview if line["message"] == "would enqueue")

    assert set(would) - set(enqueued) == {"dry_run"}
    assert set(enqueued) - set(would) == set()
    assert set(enqueued) == {
        "ts",
        "level",
        "logger",
        "message",
        "track",
        "item",
        "url",
        "executor",
    }
    assert would["dry_run"] is True
    assert (would["item"], would["url"], would["executor"]) == (
        enqueued["item"],
        enqueued["url"],
        enqueued["executor"],
    )


def test_a_normal_dispatch_emits_no_dry_run_key(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """The marker is present only when the flag is."""
    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0
    assert all("dry_run" not in line for line in json_lines(result.stdout))
    assert result.stderr == "", "a normal dispatch prints nothing new on stderr"


def test_the_dry_run_preview_lands_on_stderr(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Header, one line per match in order, tally, footer — and none of it on stdout."""
    result = runner.invoke(
        cli.app,
        ["dispatch", "--track", "vul", "--limit", "2", "--config", str(project), "--dry-run"],
    )

    assert result.exit_code == 0
    assert plain(result.stderr).splitlines() == [
        "Dry run — no workers will be enqueued",
        "",
        "  Would enqueue VUL-1 via local — VUL-1",
        "  Would enqueue VUL-2 via local — VUL-2",
        "",
        "3 items matched (limit 2).",
        "",
        "Run without --dry-run to enqueue.",
    ]
    assert "Would enqueue" not in result.stdout, "the preview is prose; stdout stays JSON"


def test_a_dry_run_drops_an_empty_title(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """No title, no dangling dash."""
    source = FakeSource([WorkItem(id="VUL-9", source="jira")])

    cli.dispatch_track(config.load(project), "vul", 1, source=source, dry_run=True)

    err = plain(capsys.readouterr().err)
    assert "  Would enqueue VUL-9 via local\n" in err
    assert "VUL-9 via local —" not in err


def test_dispatch_help_lists_the_dry_run_flag() -> None:
    result = runner.invoke(cli.app, ["dispatch", "--help"])

    assert result.exit_code == 0
    assert "--dry-run" in plain(result.output)


def test_run_invokes_the_agent_and_records_the_outcome(project: Path, records: io.StringIO) -> None:
    outcome_written(
        project,
        {
            "outcome": "resolved",
            "details": "opened a PR",
            "artifacts": [{"kind": "github:pr", "url": GOOD_ARTIFACT}],
        },
    )
    source = FakeSource(items("VUL-1"))

    cli.run_item(config.load(project), "vul", "VUL-1", source=source)

    record = last_record(records.getvalue())
    assert source.claims == ["VUL-1"]
    assert record["track"] == "vul"
    assert record["item"] == "VUL-1"
    assert record["report"]["outcome"] == "resolved"
    assert record["report"]["details"] == "opened a PR"
    assert record["report"]["verified"] is True
    assert record["effective_status"] == OutcomeStatus.RESOLVED
    assert record["exit_code"] == 0


def test_run_uses_injected_execution_steps(project: Path) -> None:
    events: list[str] = []
    seen_workdirs: list[Path] = []

    def run_agent(
        selected: config.HarnessConfig,
        text: str,
        workdir: Path,
        *,
        model: str | None,
        env: dict[str, str] | None,
    ) -> harness.HarnessResult:
        assert text
        assert workdir.is_dir()
        seen_workdirs.append(workdir)
        session = workdir / "session"
        session.mkdir()
        events.append("run")
        return harness.HarnessResult(
            report=OutcomeReport(outcome=OutcomeStatus.RESOLVED, details="runner result"),
            exit_code=0,
            session_dir=session,
        )

    def capture(session: Path | None, destination: Path | None, item: str) -> None:
        assert session is not None and session.is_dir()
        assert destination is None
        assert item == "VUL-1"
        events.append("capture")

    def verifier(report: OutcomeReport) -> OutcomeReport:
        assert not seen_workdirs[0].exists()
        events.append("verify")
        return report.model_copy(update={"details": "checked result"})

    record = cli.run_item(
        config.load(project),
        "vul",
        "VUL-1",
        source=FakeSource(items("VUL-1")),
        runner=run_agent,
        verifier=verifier,
        capture=capture,
    )
    assert record is not None
    assert record.report.details == "checked result"
    assert events == ["run", "capture", "verify"]
    assert not seen_workdirs[0].exists()


@pytest.fixture(params=["project", "sweep_project"])
def execution_case(request: pytest.FixtureRequest) -> tuple[Path, str, str | None]:
    path = request.getfixturevalue(request.param)
    return (path, "vul", "VUL-1") if request.param == "project" else (path, "reap", None)


@pytest.mark.parametrize("session_present", [False, True])
@pytest.mark.parametrize("destination_present", [False, True])
@pytest.mark.parametrize("override", [None, "trial-model"])
def test_run_injected_runner_receives_effective_inputs_and_capture_lifecycle(
    execution_case: tuple[Path, str, str | None],
    session_present: bool,
    destination_present: bool,
    override: str | None,
) -> None:
    path, track, item = execution_case
    text = path.read_text().replace('"{outcome_dir}"]', '"{outcome_dir}", "{model}"]')
    if destination_present:
        text = text.replace(
            'tracks_dir = "tracks"', 'tracks_dir = "tracks"\nartifacts_dir = "artifacts"'
        )
    path.write_text(text + f'\nmodel = "own-model"\n[{track}.env]\nLABEL = "triaged"\n')
    loaded = config.load(path)
    source = FakeSource(items("VUL-1"))
    executor = FakeExecutor()
    executor.url = "https://logs.example/run/1"
    events: list[str] = []
    workdirs: list[Path] = []
    original = OutcomeReport(outcome=OutcomeStatus.RESOLVED, details="agent report")

    def run_agent(
        selected: config.HarnessConfig,
        text: str,
        workdir: Path,
        *,
        model: str | None,
        env: dict[str, str] | None,
    ) -> harness.HarnessResult:
        assert selected == loaded.harness_config()
        assert model == (override or "own-model")
        assert env == {"LABEL": "triaged"}
        assert str(harness.outcome_path(workdir)) in text
        assert ("## Work item" in text) == (item is not None)
        assert workdir.is_dir()
        workdirs.append(workdir)
        session = workdir / "session" if session_present else None
        if session is not None:
            session.mkdir()
            (session / "evidence.txt").write_text("evidence")
        events.append("run")
        return harness.HarnessResult(original, 7, session)

    def capture(session: Path | None, destination: Path | None, key: str) -> None:
        assert workdirs[0].is_dir()
        assert (session is not None) == session_present
        if session is not None:
            assert (session / "evidence.txt").read_text() == "evidence"
        assert destination == (path.parent / "artifacts" if destination_present else None)
        assert key == (item or "sweep")
        events.append("capture")

    def verifier(report: OutcomeReport) -> OutcomeReport:
        assert report is original
        assert not workdirs[0].exists()
        events.append("verify")
        return report.model_copy(update={"verified": False})

    # All seven pre-existing parameters remain positional.
    record = cli.run_item(
        loaded,
        track,
        item,
        source,
        executor,
        False,
        override,
        runner=run_agent,
        verifier=verifier,
        capture=capture,
    )
    assert record is not None
    assert events == ["run", "capture", "verify"]
    assert not workdirs[0].exists()
    assert record.track == track and record.item == (item or "sweep")
    assert record.exit_code == 7 and record.run_url == executor.url
    assert record.report.outcome == OutcomeStatus.RESOLVED
    assert record.report.details == original.details
    assert record.report.verified is False and original.verified is None
    assert record.effective_status == OutcomeStatus.NEEDS_HUMAN
    assert record.duration_seconds >= 0
    assert source.claims == ([item] if item else [])
    assert source.rechecked == ([(item, "project = VUL")] if item else [])
    assert source.annotations == source.blocked == []
    assert loaded.track(track).model == "own-model"


@pytest.mark.parametrize("hook", ["runner", "capture", "verifier"])
def test_run_each_injected_hook_keeps_other_dynamic_defaults(
    execution_case: tuple[Path, str, str | None],
    hook: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, track, item = execution_case
    with_session_capture(path)
    outcome_written(
        path,
        {
            "outcome": "resolved",
            "details": "opened a PR",
            "artifacts": [{"kind": "github:pr", "url": MISSING_ARTIFACT}],
        },
    )
    real_run, real_capture, real_verify = harness.run, harness.capture, verify.verify
    events: list[str] = []

    def run_agent(*args: Any, **kwargs: Any) -> harness.HarnessResult:
        events.append("injected runner")
        return real_run(*args, **kwargs)

    def capture(*args: Any, **kwargs: Any) -> None:
        events.append("injected capture")
        real_capture(*args, **kwargs)

    def verifier(report: OutcomeReport) -> OutcomeReport:
        events.append("injected verifier")
        return real_verify(report)

    def default_run(*args: Any, **kwargs: Any) -> harness.HarnessResult:
        events.append("default runner")
        return real_run(*args, **kwargs)

    def default_capture(*args: Any, **kwargs: Any) -> None:
        events.append("default capture")
        real_capture(*args, **kwargs)

    def default_verify(report: OutcomeReport) -> OutcomeReport:
        events.append("default verifier")
        return real_verify(report)

    monkeypatch.setattr(harness, "run", default_run)
    monkeypatch.setattr(harness, "capture", default_capture)
    monkeypatch.setattr(verify, "verify", default_verify)
    record = cli.run_item(
        config.load(path),
        track,
        item,
        source=FakeSource(items("VUL-1")),
        runner=run_agent if hook == "runner" else None,
        capture=capture if hook == "capture" else None,
        verifier=verifier if hook == "verifier" else None,
    )
    assert events == [
        f"{'injected' if name == hook else 'default'} {name}"
        for name in ("runner", "capture", "verifier")
    ]
    assert record is not None
    assert record.report.outcome == OutcomeStatus.RESOLVED
    assert record.report.verified is False
    assert record.effective_status == OutcomeStatus.NEEDS_HUMAN
    assert (path.parent / "artifacts" / (item or "sweep") / "transcript.jsonl").read_text() == (
        "turn one\n"
    )


@pytest.mark.parametrize("failure", ["runner", "capture", "verifier"])
def test_run_injected_hook_exceptions_propagate_and_clean_workspace(
    execution_case: tuple[Path, str, str | None],
    failure: str,
    records: io.StringIO,
) -> None:
    path, track, item = execution_case
    if item is not None:
        path.write_text(path.read_text() + '\non_failure = "annotate"\n')
    source = FakeSource(items("VUL-1"))
    events: list[str] = []
    workdirs: list[Path] = []
    error = RuntimeError("callback failed")

    def step(name: str) -> None:
        events.append(name)
        if failure == name:
            raise error

    def run_agent(
        selected: config.HarnessConfig,
        text: str,
        workdir: Path,
        *,
        model: str | None,
        env: dict[str, str] | None,
    ) -> harness.HarnessResult:
        workdirs.append(workdir)
        step("runner")
        return harness.HarnessResult(OutcomeReport(outcome=OutcomeStatus.FAILED), 1)

    def capture(session: Path | None, destination: Path | None, key: str) -> None:
        assert workdirs[0].is_dir()
        step("capture")

    def verifier(report: OutcomeReport) -> OutcomeReport:
        assert not workdirs[0].exists()
        step("verifier")
        return report

    with pytest.raises(RuntimeError) as caught:
        cli.run_item(
            config.load(path),
            track,
            item,
            source=source,
            runner=run_agent,
            capture=capture,
            verifier=verifier,
        )
    assert caught.value is error
    order = ["runner", "capture", "verifier"]
    assert events == order[: order.index(failure) + 1]
    assert not workdirs[0].exists()
    lines = json_lines(records.getvalue())
    assert not any(line["message"] == "run complete" for line in lines)
    if item is None:
        assert source.annotations == source.blocked == []
    else:
        # A claimed item is recorded and written back per on_failure, not left stranded.
        (logged,) = [line for line in lines if line["message"] == "run error"]
        assert logged["stage"] == ("verify" if failure == "verifier" else "agent")
        assert [key for key, _ in source.annotations] == ["VUL-1"]
        assert source.blocked == ["VUL-1"]


@pytest.mark.parametrize(
    ("failure", "outcome", "status", "details"),
    [
        (None, OutcomeStatus.RESOLVED, OutcomeStatus.RESOLVED, "opened a PR"),
        (None, OutcomeStatus.NEEDS_HUMAN, OutcomeStatus.NEEDS_HUMAN, "opened a PR"),
        (None, OutcomeStatus.FAILED, OutcomeStatus.FAILED, "opened a PR"),
        (
            "runner",
            OutcomeStatus.RESOLVED,
            OutcomeStatus.FAILED,
            "run stopped with an error while running the agent",
        ),
        (
            "verifier",
            OutcomeStatus.RESOLVED,
            OutcomeStatus.FAILED,
            "run stopped with an error while verifying the agent's report",
        ),
    ],
)
@pytest.mark.parametrize("hook_fails", [False, True])
def test_run_post_run_sees_every_claimed_run_once(
    annotating: Path,
    records: io.StringIO,
    failure: str | None,
    outcome: OutcomeStatus,
    status: OutcomeStatus,
    details: str,
    hook_fails: bool,
) -> None:
    source = FakeSource(items("VUL-1"))
    seen: list[tuple[str, str, OutcomeStatus, str, int]] = []
    error = RuntimeError("callback failed")

    def run_agent(
        selected: config.HarnessConfig,
        text: str,
        workdir: Path,
        *,
        model: str | None,
        env: dict[str, str] | None,
    ) -> harness.HarnessResult:
        if failure == "runner":
            raise error
        return harness.HarnessResult(OutcomeReport(outcome=outcome, details="opened a PR"), 0)

    def verifier(report: OutcomeReport) -> OutcomeReport:
        if failure == "verifier":
            raise error
        return report

    def post_run(track: TrackConfig, item: WorkItem, record: Any) -> None:
        seen.append(
            (
                track.name,
                item.id,
                record.effective_status,
                record.report.details,
                len(source.annotations),
            )
        )
        if hook_fails:
            raise ValueError("hook broke")

    def invoke() -> Any:
        return cli.run_item(
            config.load(annotating),
            "vul",
            "VUL-1",
            source=source,
            runner=run_agent,
            capture=lambda *args: None,
            verifier=verifier,
            post_run=post_run,
        )

    if failure is None:
        record = invoke()
        assert record.effective_status == status
    else:
        with pytest.raises(RuntimeError) as caught:
            invoke()
        assert caught.value is error
    written = 0 if status == OutcomeStatus.RESOLVED else 1
    assert seen == [("vul", "VUL-1", status, details, written)]
    warnings = [
        line for line in json_lines(records.getvalue()) if line["message"] == "post-run hook failed"
    ]
    assert [w["error"] for w in warnings] == (["ValueError: hook broke"] if hook_fails else [])


@pytest.mark.parametrize("early", ["dry", "ineligible", "claim", "disabled", "missing-item"])
def test_run_early_returns_call_no_injected_hooks(project: Path, early: str) -> None:
    if early == "disabled":
        project.write_text(project.read_text() + "\nenabled = false\n")
    source = FakeSource(items("VUL-1"), matching=early != "ineligible", claimable=early != "claim")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an execution hook must not run")

    def invoke() -> Any:
        return cli.run_item(
            config.load(project),
            "vul",
            None if early == "missing-item" else "VUL-1",
            source=source,
            dry_run=early == "dry",
            runner=forbidden,
            capture=forbidden,
            verifier=forbidden,
            post_run=forbidden,
        )

    if early in {"disabled", "missing-item"}:
        with pytest.raises(config.ConfigError):
            invoke()
    else:
        record = invoke()
        if early == "dry":
            assert record is None
        else:
            assert record.effective_status == OutcomeStatus.NO_ACTION_NEEDED
            assert record.exit_code is None
    assert source.claims == (["VUL-1"] if early == "claim" else [])
    assert source.annotations == source.blocked == []


@pytest.mark.parametrize("early", ["dry", "disabled", "unexpected-item"])
def test_run_sweep_early_returns_call_no_injected_hooks(
    sweep_project: Path,
    no_source: None,
    early: str,
) -> None:
    if early == "disabled":
        sweep_project.write_text(sweep_project.read_text() + "\nenabled = false\n")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an execution hook must not run")

    def invoke() -> Any:
        return cli.run_item(
            config.load(sweep_project),
            "reap",
            "VUL-1" if early == "unexpected-item" else None,
            dry_run=early == "dry",
            runner=forbidden,
            capture=forbidden,
            verifier=forbidden,
            post_run=forbidden,
        )

    if early == "dry":
        assert invoke() is None
    else:
        with pytest.raises(config.ConfigError):
            invoke()


@pytest.mark.parametrize("verified", [True, False, None])
def test_run_injected_verifier_preserves_record_and_write_back(
    annotating: Path,
    records: io.StringIO,
    verified: bool | None,
) -> None:
    outcome_written(annotating, {"outcome": "resolved", "details": "agent report"})

    class RecordingSource(FakeSource):
        def annotate(self, item: WorkItem, comment: str) -> None:
            assert last_record(records.getvalue())["message"] == "run complete"
            super().annotate(item, comment)

    source = RecordingSource(items("VUL-1"))
    executor = FakeExecutor()
    executor.url = "https://logs.example/run/1"

    def verifier(report: OutcomeReport) -> OutcomeReport:
        assert report.outcome == OutcomeStatus.RESOLVED
        return report.model_copy(update={"verified": verified})

    record = cli.run_item(
        config.load(annotating),
        "vul",
        "VUL-1",
        source=source,
        executor=executor,
        verifier=verifier,
    )
    assert record is not None
    logged = last_record(records.getvalue())
    assert {key: logged[key] for key in type(record).model_fields} == record.model_dump(mode="json")
    assert record.report.outcome == OutcomeStatus.RESOLVED
    assert record.report.details == "agent report"
    assert record.report.verified is verified
    if verified is False:
        assert record.effective_status == OutcomeStatus.NEEDS_HUMAN
        assert source.blocked == ["VUL-1"]
        assert len(source.annotations) == 1
        key, comment = source.annotations[0]
        assert key == "VUL-1"
        assert "needs_human" in comment and "verification failed" in comment
        assert "agent report" in comment and executor.url in comment
    else:
        assert record.effective_status == OutcomeStatus.RESOLVED
        assert source.annotations == source.blocked == []


def test_run_records_and_writes_back_when_verification_cannot_refresh_a_token(
    annotating: Path, records: io.StringIO, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A token helper failing during the existence check is a failed check: the
    record is emitted and the failure lifecycle runs (ADR-007)."""
    mint = tmp_path / "mint.py"
    mint.write_text("import sys\nsys.exit(1)\n")
    monkeypatch.setenv("GITHUB_TOKEN_COMMAND", f"{sys.executable} {mint}")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_stale")
    outcome_written(
        annotating,
        {
            "outcome": "resolved",
            "details": "opened a PR",
            "artifacts": [{"kind": "github:pr", "url": "https://github.com/acme/api/pull/7"}],
        },
    )
    unauthorized = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    source = FakeSource(items("VUL-1"))

    record = cli.run_item(
        config.load(annotating),
        "vul",
        "VUL-1",
        source=source,
        executor=FakeExecutor(),
        verifier=lambda report: real_verify(report, unauthorized),
    )

    assert record is not None
    assert last_record(records.getvalue())["message"] == "run complete"
    assert record.report.outcome is OutcomeStatus.RESOLVED
    assert record.report.verified is False
    assert record.effective_status is OutcomeStatus.NEEDS_HUMAN
    assert source.blocked == ["VUL-1"]
    assert len(source.annotations) == 1


def test_run_flips_the_status_when_an_artifact_is_missing(
    project: Path, records: io.StringIO
) -> None:
    outcome_written(
        project,
        {
            "outcome": "resolved",
            "details": "opened a PR",
            "artifacts": [{"kind": "github:pr", "url": MISSING_ARTIFACT}],
        },
    )

    record = cli.run_item(config.load(project), "vul", "VUL-1", source=FakeSource(items("VUL-1")))

    assert record is not None, "a real run always returns its record"
    assert record.report.outcome is OutcomeStatus.RESOLVED, "the agent's report is preserved"
    assert record.report.verified is False
    assert record.effective_status is OutcomeStatus.NEEDS_HUMAN
    assert last_record(records.getvalue())["effective_status"] == OutcomeStatus.NEEDS_HUMAN


def test_run_without_artifacts_is_not_verified(project: Path, records: io.StringIO) -> None:
    outcome_written(project, {"outcome": "resolved", "details": "already fixed upstream"})

    cli.run_item(config.load(project), "vul", "VUL-1", source=FakeSource(items("VUL-1")))

    record = last_record(records.getvalue())
    assert record["report"]["verified"] is None
    assert record["effective_status"] == OutcomeStatus.RESOLVED


def test_a_lost_claim_exits_no_action_needed(project: Path, records: io.StringIO) -> None:
    source = FakeSource(items("VUL-1"), claimable=False)

    record = cli.run_item(config.load(project), "vul", "VUL-1", source=source)

    assert record is not None, "a real run always returns its record"
    assert record.effective_status is OutcomeStatus.NO_ACTION_NEEDED
    assert record.exit_code is None, "the harness never ran"
    assert last_record(records.getvalue())["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED


# --- post-claim failures: recorded, written back per policy, still nonzero ---


def test_a_missing_skill_fails_before_the_claim(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """A preflightable failure must not leave the item claimed and invisible."""
    source, _ = wired
    (project.parent / "tracks" / "remediate" / "SKILL.md").unlink()

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 1
    assert "track skill not found" in result.stdout
    assert source.claims == []


@pytest.mark.parametrize("policy", ["leave", "annotate"])
def test_an_undecodable_outcome_after_the_claim_is_recorded_and_exits_nonzero(
    project: Path, wired: tuple[FakeSource, FakeExecutor], policy: str
) -> None:
    source, executor = wired
    executor.url = "https://logs.example/run/1"
    project.write_text(project.read_text() + f'\non_failure = "{policy}"\n')
    (project.parent / "agent.py").write_text(
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_bytes(b'\\xff\\xfe')\n"
    )

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 1, "a Tina failure is not an agent outcome"
    assert isinstance(result.exception, UnicodeDecodeError)
    lines = json_lines(result.stdout)
    assert not any(line["message"] == "run complete" for line in lines)
    (error,) = [line for line in lines if line["message"] == "run error"]
    assert error["track"] == "vul" and error["item"] == "VUL-1"
    assert error["stage"] == "agent"
    assert error["report"] is None
    assert error["run_url"] == executor.url
    assert "UnicodeDecodeError" in error["error"]
    assert source.claims == ["VUL-1"]
    if policy == "annotate":
        (key, comment), *rest = source.annotations
        assert rest == [] and key == "VUL-1"
        assert executor.url in comment and "blocking" in comment
        assert source.blocked == ["VUL-1"]
    else:
        assert source.annotations == source.blocked == []


def test_a_verifier_error_keeps_the_agent_report(
    annotating: Path,
    wired: tuple[FakeSource, FakeExecutor],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, _ = wired
    pr = "https://github.com/acme/app/pull/7"
    outcome_written(
        annotating,
        {
            "outcome": "resolved",
            "details": "opened a PR",
            "artifacts": [{"kind": "github:pr", "url": pr}],
            "verified": True,
        },
    )

    def broken_verify(report: OutcomeReport, client: httpx.Client | None = None) -> OutcomeReport:
        raise CredentialError("GITHUB_TOKEN_COMMAND: helper exited 3")

    monkeypatch.setattr(verify, "verify", broken_verify)

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])

    assert result.exit_code == 1
    assert "GITHUB_TOKEN_COMMAND" in result.stdout
    lines = json_lines(result.stdout)
    assert not any(line["message"] == "run complete" for line in lines)
    (error,) = [line for line in lines if line["message"] == "run error"]
    assert error["stage"] == "verify"
    assert error["exit_code"] == 0
    assert error["report"]["outcome"] == OutcomeStatus.RESOLVED, "the agent's report is kept"
    assert error["report"]["details"] == "opened a PR"
    assert error["report"]["artifacts"][0]["url"] == pr
    assert error["report"]["verified"] is None, "verification never reached a verdict"
    assert [key for key, _ in source.annotations] == ["VUL-1"]
    assert "verifying the agent's report" in source.annotations[0][1]
    assert "GITHUB_TOKEN_COMMAND" not in source.annotations[0][1]
    assert source.blocked == ["VUL-1"]


# --- model: the track's model reaches the rendered command -------------------


@pytest.fixture
def modeled(project: Path) -> Path:
    """The project config with a {model} command and a track model."""
    text = project.read_text()
    text = text.replace('"{outcome_dir}"]', '"{outcome_dir}", "{model}"]')
    project.write_text(text + '\nmodel = "claude-sonnet-x"\n')
    script = project.parent / "agent.py"
    script.write_text(
        AGENT + 'assert sys.argv[3] == "claude-sonnet-x", "model missing from argv"\n'
    )
    return project


def test_a_real_run_hands_the_model_to_the_harness(
    modeled: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """The fake agent itself asserts the substituted argv, so a dropped model fails."""
    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(modeled)]
    )

    assert result.exit_code == 0
    assert last_record(result.stdout)["exit_code"] == 0, "the agent's asserts all passed"


def test_a_dry_run_previews_the_model_in_the_command(
    modeled: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire(monkeypatch, FakeSource(items("VUL-1")))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(modeled)])

    assert result.exit_code == 0
    assert last_record(result.stdout)["command"][-1] == "claude-sonnet-x"


# --- claim = "none": no claim, no prognosis, dedupe is the query's job -------


class NoPrognosisSource(NoClaimSource):
    """A tracker that fails the test if claim or prognosis is asked for."""

    def claim_prognosis(self, item: WorkItem) -> ClaimPrognosis:
        raise AssertionError('claim = "none" must never ask for a prognosis')


@pytest.fixture
def unclaiming(project: Path) -> Path:
    """The project config with the claim switched off."""
    project.write_text(project.read_text() + '\nclaim = "none"\n')
    return project


def test_claim_none_runs_the_agent_without_claiming(
    unclaiming: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asserted by the absence of the call: the source fails the test if asked."""
    wire(monkeypatch, NoPrognosisSource(items("VUL-1")))
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(unclaiming)])

    assert result.exception is None
    assert result.exit_code == 0
    assert last_record(result.stdout)["message"] == "run complete"


def test_a_dry_run_under_claim_none_says_dedupe_is_the_querys_job(
    unclaiming: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No prognosis is asked for, and the preview says why there is none."""
    wire(monkeypatch, NoPrognosisSource(items("VUL-1")))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(unclaiming)])
    line = last_record(result.stdout)

    assert result.exit_code == 0
    assert "dedupe is the query's job" in plain(result.stderr)
    assert set(line) & {"would_claim", "holder"} == set(), "no prognosis, no verdict fields"
    assert "command" in line, "the rest of the preview still happens"


@pytest.mark.parametrize("claimable", [True, False])
def test_a_handoff_label_claims_under_claim_none(
    unclaiming: Path, monkeypatch: pytest.MonkeyPatch, claimable: bool
) -> None:
    """The handoff label is consumed at claim, so claim = "none" still claims."""
    unclaiming.write_text(unclaiming.read_text() + 'handoff_label = "to-vul"\n')
    source = wire(monkeypatch, FakeSource(items("VUL-1"), claimable=claimable))
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(unclaiming)])
    record = last_record(result.stdout)

    assert result.exit_code == 0
    assert source.claims == ["VUL-1"]
    assert (record["report"]["details"] == "another worker holds this item") is not claimable


# --- the eligibility re-check: stale items exit before any write -------------


def test_a_stale_item_exits_no_action_needed_before_any_claim(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Assigned, closed, labeled, or worked between dispatch and worker start."""
    source = wire(monkeypatch, FakeSource(items("VUL-1"), matching=False))
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])
    record = last_record(result.stdout)

    assert result.exit_code == 0
    assert source.rechecked == [("VUL-1", "project = VUL")]
    assert source.claims == [], "the re-check comes before the claim write"
    assert record["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED
    assert "no longer matches" in record["report"]["details"]


def test_the_re_check_runs_under_claim_none_too(
    unclaiming: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """claim = "none" is exactly what opens the hole the re-check closes."""
    source = wire(monkeypatch, NoClaimSource(items("VUL-1"), matching=False))
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(unclaiming)])

    assert result.exit_code == 0
    assert source.rechecked == [("VUL-1", "project = VUL")]
    assert last_record(result.stdout)["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED


def test_a_github_milestone_change_after_dispatch_stops_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dispatched on milestone v1, moved to v2 before the worker starts.

    The real GitHub adapter over fake HTTP, under claim = "none", where the
    re-check is the only guard: no write reaches the tracker and the harness
    never runs.
    """
    ran = tmp_path / "harness-ran"
    track = tmp_path / "tracks" / "remediate"
    track.mkdir(parents=True)
    (track / "SKILL.md").write_text("# Remediate the vulnerability\n")
    touch = f"import pathlib; pathlib.Path({str(ran)!r}).touch()"
    path = tmp_path / "tina.toml"
    path.write_text(
        f"""
harness = "fake"
tracks_dir = "tracks"

[harnesses.fake]
command = ["{sys.executable}", "-c", "{touch}", "{{prompt_file}}"]

[gh]
source = "github"
repo = "acme/api"
query = "repo:acme/api is:issue is:open milestone:v1"
track = "remediate"
result = "github:pr"
claim = "none"
"""
    )
    milestone = {"title": "v1"}
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        issue = {
            "number": 7,
            "title": "t",
            "state": "open",
            "milestone": milestone,
            "repository_url": "https://api.github.com/repos/acme/api",
        }
        if request.url.path == "/search/issues":
            return httpx.Response(200, json={"items": [issue]})
        return httpx.Response(200, json=issue)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        sources,
        "build",
        lambda track, client=client, **kw: GitHubSource(
            repo="acme/api", client=client, bot_login="bot"
        ),
    )
    executor = FakeExecutor()
    monkeypatch.setattr(executors, "build", lambda config: executor)

    dispatched = runner.invoke(cli.app, ["dispatch", "--track", "gh", "--config", str(path)])
    assert dispatched.exit_code == 0
    assert executor.enqueued == [("gh", "acme/api#7")]

    milestone["title"] = "v2"
    result = runner.invoke(
        cli.app, ["run", "--track", "gh", "--item", "acme/api#7", "--config", str(path)]
    )

    assert result.exit_code == 0
    assert last_record(result.stdout)["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED
    assert all(method == "GET" for method, _ in requests), "no claim or other write"
    assert not ran.exists(), "the harness must not run"


def test_an_eligible_item_proceeds_to_the_claim(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    source, _ = wired

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 0
    assert source.rechecked == [("VUL-1", "project = VUL")]
    assert source.claims == ["VUL-1"]
    assert last_record(result.stdout)["message"] == "run complete"


def test_a_dry_run_surfaces_a_stale_verdict(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stale means there is nothing after the re-check to preview."""
    wire(monkeypatch, FakeSource(items("VUL-1"), matching=False))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])
    line = last_record(result.stdout)

    assert result.exit_code == 0
    assert line["matches"] is False
    assert line["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED
    assert set(line) & {"would_claim", "holder", "command"} == set()
    assert "no longer matches" in plain(result.stderr)


def test_a_dry_run_surfaces_an_eligible_verdict(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire(monkeypatch, FakeSource(items("VUL-1")))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 0
    assert last_record(result.stdout)["matches"] is True


# --- per-track env: the harness subprocess sees it; nothing else does --------


@pytest.fixture
def env_configured(project: Path) -> Path:
    """The project config with a [vul.env] table, and an agent that checks it."""
    project.write_text(project.read_text() + '\n[vul.env]\nTRIAGED_LABEL = "bot-triaged"\n')
    script = project.parent / "agent.py"
    script.write_text(
        AGENT + 'import os\nassert os.environ["TRIAGED_LABEL"] == "bot-triaged", "env missing"\n'
    )
    return project


def test_the_harness_subprocess_sees_the_track_env(
    env_configured: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """The fake agent itself asserts the variable, so a dropped table fails."""
    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(env_configured)])

    assert result.exit_code == 0
    assert last_record(result.stdout)["exit_code"] == 0, "the agent's asserts all passed"


def test_dispatch_is_untouched_by_the_track_env(
    env_configured: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """The table is for the harness subprocess only; the dispatcher never reads it."""
    _, executor = wired

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(env_configured)])

    assert result.exit_code == 0
    assert executor.enqueued == [("vul", "VUL-1")]


# --- on_failure: a bad run leaves a trace and stops matching -----------------

RUN_ARGV = ["run", "--track", "vul", "--item", "VUL-1"]


@pytest.fixture
def annotating(project: Path) -> Path:
    """The project config with lifecycle write-back switched on."""
    project.write_text(project.read_text() + '\non_failure = "annotate"\n')
    return project


def test_a_failed_run_is_annotated_and_blocked(
    annotating: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    source, executor = wired
    executor.url = "https://logs.example/run/1"
    outcome_written(annotating, {"outcome": "failed", "details": "no credentials for the repo"})

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])

    assert result.exit_code == 0
    (annotated_item, comment), *rest = source.annotations
    assert rest == []
    assert annotated_item == "VUL-1"
    assert "failed" in comment
    assert "no credentials for the repo" in comment
    assert "https://logs.example/run/1" in comment
    assert source.blocked == ["VUL-1"]


def test_a_needs_human_run_is_annotated_and_blocked(
    annotating: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """The agent correctly concluded a person must decide; a person has to find out."""
    source, _ = wired
    outcome_written(annotating, {"outcome": "needs_human", "details": "two plausible fixes"})

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])

    assert result.exit_code == 0
    assert [item for item, _ in source.annotations] == ["VUL-1"]
    assert "needs_human" in source.annotations[0][1]
    assert source.blocked == ["VUL-1"]


def test_a_lying_resolved_run_is_annotated_and_blocked(
    annotating: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """The track-that-lies case: verification failure flows through effective status."""
    source, _ = wired
    outcome_written(
        annotating,
        {
            "outcome": "resolved",
            "details": "opened a PR",
            "artifacts": [{"kind": "github:pr", "url": MISSING_ARTIFACT}],
        },
    )

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])
    record = last_record(result.stdout)

    assert result.exit_code == 0
    assert record["report"]["outcome"] == "resolved", "the agent's report is preserved"
    assert record["effective_status"] == OutcomeStatus.NEEDS_HUMAN
    comment = source.annotations[0][1]
    assert "needs_human" in comment
    assert "verification failed" in comment
    assert source.blocked == ["VUL-1"]


def test_clean_outcomes_write_nothing(
    annotating: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Verified resolved and no_action_needed leave the item untouched."""
    source, _ = wired
    outcome_written(
        annotating,
        {
            "outcome": "resolved",
            "details": "opened a PR",
            "artifacts": [{"kind": "github:pr", "url": GOOD_ARTIFACT}],
        },
    )
    assert runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)]).exit_code == 0

    outcome_written(annotating, {"outcome": "no_action_needed", "details": "already fixed"})
    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])

    assert result.exit_code == 0
    assert source.annotations == []
    assert source.blocked == []


def test_a_lost_claim_writes_nothing(annotating: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another worker holds the item; nothing failed and nothing is blocked."""
    source = wire(monkeypatch, FakeSource(items("VUL-1"), claimable=False))
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])

    assert result.exit_code == 0
    assert source.annotations == []
    assert source.blocked == []


def test_leave_is_the_default_and_writes_nothing(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Today's behavior is preserved unless a track opts in."""
    source, _ = wired
    outcome_written(project, {"outcome": "failed", "details": "poison pill"})

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 0
    assert last_record(result.stdout)["effective_status"] == OutcomeStatus.FAILED
    assert source.annotations == []
    assert source.blocked == []


def test_the_comment_omits_the_link_when_the_executor_cannot_tell(
    annotating: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """No link line at all — never "logs unavailable"."""
    source, _ = wired
    outcome_written(annotating, {"outcome": "failed", "details": "boom"})

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])
    comment = source.annotations[0][1]

    assert result.exit_code == 0
    assert "Run logs" not in comment
    assert "unavailable" not in comment


def test_write_back_happens_after_the_record_is_logged(
    annotating: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """An annotate/block problem can never change the recorded outcome."""
    source, _ = wired
    outcome_written(annotating, {"outcome": "failed", "details": "boom"})

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(annotating)])
    messages = [line["message"] for line in json_lines(result.stdout)]

    assert result.exit_code == 0
    assert "run complete" in messages
    assert last_record(result.stdout)["effective_status"] == OutcomeStatus.FAILED
    assert source.annotations, "the write-back still happened"


# --- run_url: the executor's deep link, on every record ----------------------


def test_the_run_record_carries_the_executors_run_url(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Present for every outcome, not only failures."""
    _, executor = wired
    executor.url = "https://logs.example/run/1"

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )

    assert result.exit_code == 0
    assert last_record(result.stdout)["run_url"] == "https://logs.example/run/1"


def test_run_url_is_null_when_the_executor_cannot_tell(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )

    assert result.exit_code == 0
    assert last_record(result.stdout)["run_url"] is None


def test_a_lost_claim_record_still_carries_the_run_url(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire(monkeypatch, FakeSource(items("VUL-1"), claimable=False))
    executor = FakeExecutor()
    executor.url = "https://logs.example/run/2"
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )
    record = last_record(result.stdout)

    assert result.exit_code == 0
    assert record["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED
    assert record["run_url"] == "https://logs.example/run/2"


# --- dry run: everything a run does except the parts that change something ---

DRY_RUN_ARGV = ["run", "--track", "vul", "--item", "VUL-1", "--dry-run"]


def test_a_dry_run_never_claims(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The item was fetched; the claim was not attempted."""
    wire(monkeypatch, NoClaimSource(items("VUL-1")))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])

    assert result.exception is None
    assert result.exit_code == 0


def test_a_dry_run_runs_no_harness(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No subprocess, ever. `harness.run` is where every one of them starts."""
    wire(monkeypatch, FakeSource(items("VUL-1")))

    def fail(*args: Any, **kwargs: Any) -> harness.HarnessResult:
        raise AssertionError("harness.run must not be called for a dry run")

    monkeypatch.setattr(harness, "run", fail)

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])

    assert result.exception is None
    assert result.exit_code == 0


def test_a_dry_run_logs_one_would_run_line(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The machine surface: `would run`, never `run complete`, and no run to report."""
    wire(monkeypatch, FakeSource(items("VUL-1")))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])
    lines = json_lines(result.stdout)

    assert result.exit_code == 0
    assert [line["message"] for line in lines] == ["would run"]
    assert set(lines[0]) == {
        "ts",
        "level",
        "logger",
        "message",
        "dry_run",
        "track",
        "item",
        "matches",
        "would_claim",
        "holder",
        "harness",
        "command",
        "prompt_file",
        "prompt_chars",
        "duration_seconds",
    }
    assert (lines[0]["dry_run"], lines[0]["would_claim"], lines[0]["holder"]) == (True, True, "")
    assert (lines[0]["track"], lines[0]["item"]) == ("vul", "VUL-1")
    assert lines[0]["harness"] == "fake"


def test_a_dry_run_of_a_held_item_stops_at_the_claim(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No prompt, no command — the real run would not get that far either."""
    wire(monkeypatch, FakeSource(items("VUL-1"), claimable=False, holder="alice"))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])
    line = last_record(result.stdout)

    assert result.exit_code == 0, "a preview of an item somebody holds is not an error"
    assert line["would_claim"] is False
    assert line["holder"] == "alice"
    assert line["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED
    assert set(line) & {"harness", "command", "prompt_file", "prompt_chars"} == set()
    assert plain(result.stderr).splitlines() == [
        "Dry run — nothing will be claimed and no agent will run",
        "",
        "  Would not claim VUL-1 — held by alice; the run would exit no_action_needed",
        "",
        "Run without --dry-run to claim VUL-1 and run the agent.",
    ]


def test_a_dry_run_assembles_the_real_prompt(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read what was written, not merely that a path was printed."""
    wire(monkeypatch, FakeSource(items("VUL-1")))

    track_dir = project.parent / "tracks" / "remediate"
    (track_dir / "SKILL.md").write_text(
        "---\nname: remediate\n---\n\n# Remediate the vulnerability\n"
    )

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])
    line = last_record(result.stdout)
    prompt_file = Path(line["prompt_file"])
    text = prompt_file.read_text(encoding="utf-8")

    assert prompt_file.name == "prompt.md"
    assert "Remediate the vulnerability" in text, "the track skill is in the prompt"
    assert str(track_dir.resolve()) in text, "the prompt is anchored to the skill root"
    assert "name: remediate" not in text, "frontmatter is stripped"
    assert "VUL-1" in text, "the work item is in the prompt"
    assert str(prompt_file.parent / "outcome.json") in text, "and where to write the outcome"
    assert line["prompt_chars"] == len(text)


def test_the_dry_run_command_is_the_one_a_real_run_would_invoke(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendered through the same ArgvTemplate call `harness.run` makes."""
    wire(monkeypatch, FakeSource(items("VUL-1")))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])
    line = last_record(result.stdout)
    prompt_file = Path(line["prompt_file"])

    expected = config.load(project).harness_config().command.render(prompt_file, prompt_file.parent)
    assert line["command"] == expected


def _would_run_command(stderr: str) -> str:
    """Extract the printed shell command from a dry-run preview on stderr."""
    prefix = "  Would run: "
    for line in plain(stderr).splitlines():
        if line.startswith(prefix):
            return line.removeprefix(prefix)
    raise AssertionError(f"missing {prefix!r} line in preview: {stderr!r}")


def _env_outcome_agent_script() -> str:
    """Return a fake harness script that writes outcome.json solely via TINA_OUTCOME_PATH."""
    return (
        "import json, os, pathlib, sys\n"
        "prompt = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        f"assert '\"${harness.OUTCOME_PATH_VAR}\"' in prompt\n"
        f"target = pathlib.Path(os.environ[{harness.OUTCOME_PATH_VAR!r}])\n"
        "target.write_text(\n"
        "    json.dumps({'outcome': 'resolved', 'details': 'reported through env var'}),\n"
        "    encoding='utf-8',\n"
        ")\n"
    )


def test_the_run_preview_lands_on_stderr(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Header, the four steps in order, footer — and none of it on stdout."""
    wire(monkeypatch, FakeSource(items("VUL-1")))

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])
    line = last_record(result.stdout)
    outcome_file = harness.outcome_path(Path(line["prompt_file"]).parent)
    outcome_env = f"{harness.OUTCOME_PATH_VAR}={shlex.quote(str(outcome_file))}"

    assert result.exit_code == 0
    assert plain(result.stderr).splitlines() == [
        "Dry run — nothing will be claimed and no agent will run",
        "",
        "  Would claim VUL-1 — unassigned",
        f"  Prompt assembled: {line['prompt_file']} ({line['prompt_chars']} chars)",
        f"  Would run: {outcome_env} {shlex.join(line['command'])}",
        "  Would verify artifacts and record the outcome from the agent's outcome.json",
        "",
        "Run without --dry-run to claim VUL-1 and run the agent.",
    ]
    assert "Would claim" not in result.stdout, "the preview is prose; stdout stays JSON"


@pytest.mark.parametrize(
    "temp_subdir",
    ["plain-tmp", "dir with 'single' \"double\" and $HOME"],
)
def test_the_dry_run_command_exports_outcome_path_when_executed(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    temp_subdir: str,
) -> None:
    """Copy-pasting the preview command sets TINA_OUTCOME_PATH without leaking other env."""
    wire(monkeypatch, NoClaimSource(items("VUL-1")))

    def fail_executor(cfg: config.Config) -> executors.Executor:
        raise AssertionError("executors.build must not be called for a dry run")

    def fail_harness(*args: Any, **kwargs: Any) -> harness.HarnessResult:
        raise AssertionError("harness.run must not be called for a dry run")

    monkeypatch.setattr(executors, "build", fail_executor)
    monkeypatch.setattr(harness, "run", fail_harness)
    monkeypatch.delenv(harness.OUTCOME_PATH_VAR, raising=False)
    monkeypatch.setenv("JIRA_API_TOKEN", "ambient-jira-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-github-secret")

    temp_root = tmp_path / temp_subdir
    temp_root.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    project.write_text(
        project.read_text(encoding="utf-8") + '\n[vul.env]\nTRACK_SECRET = "track-secret-value"\n',
        encoding="utf-8",
    )
    (project.parent / "agent.py").write_text(_env_outcome_agent_script(), encoding="utf-8")

    result = runner.invoke(cli.app, [*DRY_RUN_ARGV, "--config", str(project)])
    line = last_record(result.stdout)
    prompt_file = Path(line["prompt_file"])
    outcome_file = harness.outcome_path(prompt_file.parent)
    expected_argv = (
        config.load(project).harness_config().command.render(prompt_file, prompt_file.parent)
    )

    assert result.exception is None
    assert result.exit_code == 0
    assert line["message"] == "would run"
    assert line["command"] == expected_argv
    assert outcome_file.is_relative_to(temp_root)
    assert harness.OUTCOME_PATH_VAR not in os.environ
    assert not outcome_file.exists()

    for secret in (
        "ambient-jira-secret",
        "ambient-github-secret",
        "track-secret-value",
        "TRACK_SECRET",
    ):
        assert secret not in result.stderr
        assert secret not in result.stdout

    printed_command = _would_run_command(result.stderr)
    assert f"{harness.OUTCOME_PATH_VAR}={shlex.quote(str(outcome_file))}" in printed_command

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shell_env = {k: v for k, v in os.environ.items() if k != harness.OUTCOME_PATH_VAR}
    completed = subprocess.run(
        ["/bin/sh", "-c", printed_command],
        check=False,
        cwd=elsewhere,
        env=shell_env,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert outcome_file.exists()
    report = harness.read_outcome(outcome_file, completed.returncode)
    assert report.outcome is OutcomeStatus.RESOLVED
    assert report.details == "reported through env var"


def test_a_normal_run_is_unaffected(project: Path, wired: tuple[FakeSource, FakeExecutor]) -> None:
    """The flag adds a mode; it does not change the one that was already there."""
    source, _ = wired

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )

    assert result.exit_code == 0
    assert source.claims == ["VUL-1"]
    assert last_record(result.stdout)["message"] == "run complete"
    assert all("dry_run" not in line for line in json_lines(result.stdout))
    assert result.stderr == "", "a normal run prints nothing new on stderr"


def test_run_help_lists_the_dry_run_flag() -> None:
    result = runner.invoke(cli.app, ["run", "--help"])

    assert result.exit_code == 0
    assert "--dry-run" in plain(result.output)


# --- the control plane: paused and max_concurrency ---------------------------


class NoQuerySource(FakeSource):
    """A tracker that fails the test if the query a paused dispatch must skip runs."""

    def query(self, q: str) -> list[WorkItem]:
        raise AssertionError("a paused dispatch must never query")


def test_a_paused_dispatch_exits_zero_and_enqueues_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused is working as intended, not an error."""
    monkeypatch.setenv("TINA_CONTROL_INLINE", "paused = true")
    source, executor = NoQuerySource(items("VUL-1")), FakeExecutor()
    monkeypatch.setattr(sources, "build", lambda track, client=None, **kw: source)
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exception is None
    assert result.exit_code == 0
    assert executor.enqueued == []
    assert any(line["message"] == "dispatch paused" for line in json_lines(result.stdout))


def test_a_paused_dispatch_needs_no_tracker_credentials(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kill switch fires before the source is built: no JIRA_* env, still 0."""
    monkeypatch.setenv("TINA_CONTROL_INLINE", "paused = true")

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0


def test_max_concurrency_lowers_the_limit(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, executor = wired
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 2")

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--limit", "5", "--config", str(project)]
    )
    record = next(line for line in json_lines(result.stdout) if line["message"] == "dispatching")

    assert result.exit_code == 0
    assert executor.enqueued == [("vul", "VUL-1"), ("vul", "VUL-2")]
    assert record["limit"] == 5
    assert record["effective_limit"] == 2
    assert record["limit_origin"] == "max_concurrency"


def test_the_limit_stands_when_below_max_concurrency(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control file can only lower the caller's ceiling, never raise it."""
    _, executor = wired
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 5")

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--limit", "1", "--config", str(project)]
    )
    record = next(line for line in json_lines(result.stdout) if line["message"] == "dispatching")

    assert result.exit_code == 0
    assert executor.enqueued == [("vul", "VUL-1")]
    assert record["effective_limit"] == 1
    assert record["limit_origin"] == "--limit"


def test_dispatch_without_a_control_plane_reports_its_own_limit(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """With no --limit, no track cap, and no control file, the conservative
    default applies and the record says so."""
    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])
    lines = json_lines(result.stdout)
    record = next(line for line in lines if line["message"] == "dispatching")

    assert result.exit_code == 0
    assert record["effective_limit"] == cli.DEFAULT_LIMIT == 1
    assert record["limit_origin"] == "default"
    assert all(line["message"] != "control policy" for line in lines), "defaults log nothing"


def test_a_dry_run_reports_it_would_pause(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A preview that ignored the kill switch would mislead when it matters most."""
    monkeypatch.setenv("TINA_CONTROL_INLINE", "paused = true")

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--dry-run"]
    )
    line = next(line for line in json_lines(result.stdout) if line["message"] == "would pause")

    assert result.exit_code == 0
    assert line["dry_run"] is True
    assert all(rec["message"] != "dispatch paused" for rec in json_lines(result.stdout))
    assert "Would exit paused" in plain(result.stderr)


def test_a_dry_run_previews_the_effective_limit(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 2")

    result = runner.invoke(
        cli.app,
        ["dispatch", "--track", "vul", "--limit", "5", "--config", str(project), "--dry-run"],
    )
    previewed = [
        line["item"] for line in json_lines(result.stdout) if line["message"] == "would enqueue"
    ]

    assert result.exit_code == 0
    assert previewed == ["VUL-1", "VUL-2"]
    assert "Would apply control policy from TINA_CONTROL_INLINE" in plain(result.stderr)
    assert "3 items matched (limit 2)." in plain(result.stderr)


def test_run_ignores_a_paused_control_plane(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An item already claimed is worth more finished than stopped."""
    source, _ = wired
    monkeypatch.setenv("TINA_CONTROL_INLINE", "paused = true")

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )

    assert result.exit_code == 0
    assert source.claims == ["VUL-1"]
    assert last_record(result.stdout)["message"] == "run complete"


def test_run_never_reads_the_control_plane(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    """I1, asserted by the absence of the call: the worker never sees policy."""

    def fail(configured_path: Path | None = None) -> control.LoadedPolicy:
        raise AssertionError("tina run must never read the control plane")

    monkeypatch.setattr(control, "load", fail)

    result = runner.invoke(
        cli.app, ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project)]
    )

    assert result.exception is None
    assert result.exit_code == 0


# --- sweep tracks: one worker, no item, no claim ------------------------------

SWEEP_CONFIG = """
harness = "fake"
tracks_dir = "tracks"

[harnesses.fake]
command = ["{python}", "{script}", "{{prompt_file}}", "{{outcome_dir}}"]

[reap]
mode = "sweep"
"""

# A fake sweep agent: it fails the run if a work item block reaches the prompt.
SWEEP_AGENT = """\
import pathlib, sys
prompt = pathlib.Path(sys.argv[1]).read_text()
outcome = pathlib.Path(__file__).with_name("outcome_to_write.json").read_text()
assert "Reap stuck claims" in prompt, "track skill missing from prompt"
assert "## Work item" not in prompt, "a sweep prompt has no work item block"
pathlib.Path(sys.argv[2], "outcome.json").write_text(outcome)
"""


@pytest.fixture
def sweep_project(tmp_path: Path) -> Path:
    """A sweep track: a config, a skill, and an agent that rejects a work item."""
    script = tmp_path / "agent.py"
    script.write_text(SWEEP_AGENT)
    (script.parent / "outcome_to_write.json").write_text(
        json.dumps({"outcome": "resolved", "details": "nothing stuck"})
    )

    track = tmp_path / "tracks" / "reap"
    track.mkdir(parents=True)
    (track / "SKILL.md").write_text("# Reap stuck claims\n")

    path = tmp_path / "tina.toml"
    path.write_text(SWEEP_CONFIG.format(python=sys.executable, script=script))
    return path


@pytest.fixture
def no_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sweep must never build a source; the factory fails the test if asked."""

    def fail(track: Any, client: Any = None) -> Any:
        raise AssertionError("a sweep track must never build a source")

    monkeypatch.setattr(sources, "build", fail)


def test_a_sweep_dispatch_enqueues_one_worker_with_no_item(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No query ran — asserted by the absence of the source itself."""
    executor = FakeExecutor()
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(cli.app, ["dispatch", "--track", "reap", "--config", str(sweep_project)])

    assert result.exception is None
    assert result.exit_code == 0
    assert executor.enqueued == [("reap", None)]


def test_the_limit_does_not_apply_to_a_sweep(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = FakeExecutor()
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "reap", "--limit", "5", "--config", str(sweep_project)]
    )

    assert result.exit_code == 0
    assert executor.enqueued == [("reap", None)], "a sweep is always exactly one worker"


def test_a_paused_sweep_dispatch_enqueues_nothing(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paused wins, before the sweep branch is even reached."""
    monkeypatch.setenv("TINA_CONTROL_INLINE", "paused = true")
    executor = FakeExecutor()
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(cli.app, ["dispatch", "--track", "reap", "--config", str(sweep_project)])

    assert result.exit_code == 0
    assert executor.enqueued == []
    assert any(line["message"] == "dispatch paused" for line in json_lines(result.stdout))


def test_max_concurrency_zero_holds_the_sweep(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep launch counts as one worker, so a zero throttle launches none."""
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 0")
    executor = FakeExecutor()
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(cli.app, ["dispatch", "--track", "reap", "--config", str(sweep_project)])
    record = next(line for line in json_lines(result.stdout) if line["message"] == "dispatching")

    assert result.exit_code == 0
    assert executor.enqueued == []
    assert record["workers"] == 0
    assert record["limit_origin"] == "max_concurrency"


def test_a_live_sweep_worker_holds_the_next_sweep(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An hour-long sweep on a 15-minute scheduler must not stack four deep."""
    executor = FakeExecutor(in_flight=[cli.SWEEP_ITEM])
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(cli.app, ["dispatch", "--track", "reap", "--config", str(sweep_project)])
    record = next(line for line in json_lines(result.stdout) if line["message"] == "dispatching")

    assert result.exit_code == 0
    assert executor.enqueued == []
    assert record["workers"] == 0
    assert record["limit_origin"] == "in_flight"
    assert any(
        line["message"] == "already in flight" and line["item"] == "sweep"
        for line in json_lines(result.stdout)
    )


def test_a_sweep_dispatch_dry_run_builds_no_executor(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(cfg: config.Config) -> executors.Executor:
        raise AssertionError("executors.build must not be called for a dry run")

    monkeypatch.setattr(executors, "build", fail)

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "reap", "--config", str(sweep_project), "--dry-run"]
    )
    would = next(line for line in json_lines(result.stdout) if line["message"] == "would enqueue")

    assert result.exception is None
    assert result.exit_code == 0
    assert would["item"] == "sweep"
    assert would["dry_run"] is True
    assert "Would enqueue one sweep worker via local" in plain(result.stderr)


def test_a_sweep_run_needs_no_item_and_never_claims(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fake agent itself asserts no work item reached the prompt."""
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())

    result = runner.invoke(cli.app, ["run", "--track", "reap", "--config", str(sweep_project)])
    record = last_record(result.stdout)

    assert result.exception is None
    assert result.exit_code == 0
    assert record["message"] == "run complete"
    assert record["item"] == "sweep", "the record carries the stable marker"
    assert record["exit_code"] == 0, "the agent's asserts all passed"
    assert record["effective_status"] == OutcomeStatus.RESOLVED


def test_an_item_on_a_sweep_track_is_refused(sweep_project: Path, no_source: None) -> None:
    result = runner.invoke(
        cli.app, ["run", "--track", "reap", "--item", "VUL-1", "--config", str(sweep_project)]
    )

    assert result.exit_code == 1
    message = last_record(result.stdout)["message"]
    assert "'reap'" in message
    assert "--item" in message


def test_sweep_verification_is_unchanged(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep that lies about its artifacts is flipped to needs_human like any run."""
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())
    outcome_written(
        sweep_project,
        {
            "outcome": "resolved",
            "details": "filed an issue",
            "artifacts": [{"kind": "github:issue", "url": MISSING_ARTIFACT}],
        },
    )

    result = runner.invoke(cli.app, ["run", "--track", "reap", "--config", str(sweep_project)])
    record = last_record(result.stdout)

    assert result.exit_code == 0
    assert record["report"]["verified"] is False
    assert record["effective_status"] == OutcomeStatus.NEEDS_HUMAN


def test_a_sweep_dry_run_previews_the_command(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No claim to preview, so the line-up is prompt, command, verification."""

    def fail(*args: Any, **kwargs: Any) -> harness.HarnessResult:
        raise AssertionError("harness.run must not be called for a dry run")

    monkeypatch.setattr(harness, "run", fail)

    result = runner.invoke(
        cli.app, ["run", "--track", "reap", "--config", str(sweep_project), "--dry-run"]
    )
    line = last_record(result.stdout)
    outcome_file = harness.outcome_path(Path(line["prompt_file"]).parent)
    outcome_env = f"{harness.OUTCOME_PATH_VAR}={shlex.quote(str(outcome_file))}"

    assert result.exception is None
    assert result.exit_code == 0
    assert line["message"] == "would run"
    assert line["item"] == "sweep"
    assert "command" in line
    assert set(line) & {"matches", "would_claim", "holder"} == set(), "nothing to claim or re-check"
    assert (
        f"  Would run: {outcome_env} {shlex.join(line['command'])}"
        in plain(result.stderr).splitlines()
    )


def test_a_sweep_dry_run_command_exports_outcome_path_when_executed(
    sweep_project: Path,
    tmp_path: Path,
    no_source: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sweep dry-run preview command exports TINA_OUTCOME_PATH safely when run."""

    def fail_executor(cfg: config.Config) -> executors.Executor:
        raise AssertionError("executors.build must not be called for a dry run")

    def fail_harness(*args: Any, **kwargs: Any) -> harness.HarnessResult:
        raise AssertionError("harness.run must not be called for a dry run")

    monkeypatch.setattr(executors, "build", fail_executor)
    monkeypatch.setattr(harness, "run", fail_harness)
    monkeypatch.delenv(harness.OUTCOME_PATH_VAR, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-sweep-secret")

    temp_root = tmp_path / "sweep 'quoted' dir"
    temp_root.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    sweep_project.write_text(
        sweep_project.read_text(encoding="utf-8")
        + '\n[reap.env]\nSWEEP_SECRET = "sweep-secret-value"\n',
        encoding="utf-8",
    )
    (sweep_project.parent / "agent.py").write_text(_env_outcome_agent_script(), encoding="utf-8")

    result = runner.invoke(
        cli.app, ["run", "--track", "reap", "--config", str(sweep_project), "--dry-run"]
    )
    line = last_record(result.stdout)
    prompt_file = Path(line["prompt_file"])
    outcome_file = harness.outcome_path(prompt_file.parent)
    expected_argv = (
        config.load(sweep_project).harness_config().command.render(prompt_file, prompt_file.parent)
    )

    assert result.exception is None
    assert result.exit_code == 0
    assert line["message"] == "would run"
    assert line["item"] == "sweep"
    assert line["command"] == expected_argv
    assert outcome_file.is_relative_to(temp_root)
    assert harness.OUTCOME_PATH_VAR not in os.environ
    assert not outcome_file.exists()

    for secret in ("ambient-sweep-secret", "sweep-secret-value", "SWEEP_SECRET"):
        assert secret not in result.stderr
        assert secret not in result.stdout

    printed_command = _would_run_command(result.stderr)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shell_env = {k: v for k, v in os.environ.items() if k != harness.OUTCOME_PATH_VAR}
    completed = subprocess.run(
        ["/bin/sh", "-c", printed_command],
        check=False,
        cwd=elsewhere,
        env=shell_env,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert outcome_file.exists()
    report = harness.read_outcome(outcome_file, completed.returncode)
    assert report.outcome is OutcomeStatus.RESOLVED
    assert report.details == "reported through env var"


def test_status_refuses_a_sweep_track(sweep_project: Path, no_source: None) -> None:
    """There is no queue to count; a made-up zero would only mislead."""
    result = runner.invoke(cli.app, ["status", "--track", "reap", "--config", str(sweep_project)])

    assert result.exit_code == 1
    message = last_record(result.stdout)["message"]
    assert "'reap'" in message
    assert "sweep" in message


# --- artifact capture: whatever landed in {session_dir} survives the run -----


def with_session_capture(config_path: Path, artifacts: bool = True) -> Path:
    """Point the fake command at {session_dir}, and set artifacts_dir when asked.

    The agent writes a transcript there, so the assertion is on a file the
    harness actually produced, not on the directory existing.
    """
    text = config_path.read_text()
    text = text.replace('"{outcome_dir}"]', '"{outcome_dir}", "{session_dir}"]')
    if artifacts:
        text = text.replace(
            'tracks_dir = "tracks"', 'tracks_dir = "tracks"\nartifacts_dir = "artifacts"'
        )
    config_path.write_text(text)
    script = config_path.parent / "agent.py"
    script.write_text(
        script.read_text()
        + "pathlib.Path(sys.argv[3], 'transcript.jsonl').write_text('turn one\\n')\n"
    )
    return config_path


def test_session_files_arrive_under_the_item(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    with_session_capture(project)

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 0
    assert last_record(result.stdout)["message"] == "run complete"
    copied = project.parent / "artifacts" / "VUL-1" / "transcript.jsonl"
    assert copied.read_text() == "turn one\n"


def test_a_failed_run_is_still_captured(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """Any outcome: a failing track is exactly when the transcript matters."""
    with_session_capture(project)
    outcome_written(project, {"outcome": "failed", "details": "plausible nonsense"})

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 0
    assert (project.parent / "artifacts" / "VUL-1" / "transcript.jsonl").exists()


def test_a_capture_failure_leaves_the_run_record_unchanged(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Best-effort: logged, never raised, and the record is what it would have been."""
    with_session_capture(project)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("bucket mount went away")

    monkeypatch.setattr(harness.shutil, "copytree", boom)

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])
    record = last_record(result.stdout)

    assert result.exception is None
    assert result.exit_code == 0
    assert record["message"] == "run complete"
    assert record["effective_status"] == OutcomeStatus.NO_ACTION_NEEDED
    assert any(line["message"] == "artifact capture failed" for line in json_lines(result.stdout))


def test_unset_artifacts_dir_copies_nothing_and_warns_nothing(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """{session_dir} still substitutes, so one harness table works everywhere."""
    with_session_capture(project, artifacts=False)

    result = runner.invoke(cli.app, [*RUN_ARGV, "--config", str(project)])

    assert result.exit_code == 0
    assert last_record(result.stdout)["exit_code"] == 0, "the agent wrote into {session_dir}"
    assert not (project.parent / "artifacts").exists()
    assert all("capture" not in line["message"] for line in json_lines(result.stdout)), (
        "nothing to do is not a warning"
    )


def test_a_sweep_run_captures_under_the_sweep_marker(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_session_capture(sweep_project)
    monkeypatch.setattr(executors, "build", lambda config: FakeExecutor())

    result = runner.invoke(cli.app, ["run", "--track", "reap", "--config", str(sweep_project)])

    assert result.exit_code == 0
    copied = sweep_project.parent / "artifacts" / "sweep" / "transcript.jsonl"
    assert copied.read_text() == "turn one\n"


# --- status: two counts, no writes ------------------------------------------


def test_status_reports_both_counts_on_stderr(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The human half, byte for byte. Both labels are 10 wide, so nothing is padded."""
    wire(monkeypatch, FakeSource(items("VUL-1", "VUL-2"), held=items("VUL-7")))

    result = runner.invoke(cli.app, ["status", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0
    assert plain(result.stderr).splitlines() == [
        "Track vul",
        "",
        "  unclaimed: 2",
        "  in flight: 1",
    ]


def test_status_logs_one_line_with_dispatchs_field_names(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine half: exactly one line, and `matched` means what it means in dispatch."""
    source = wire(monkeypatch, FakeSource(items("VUL-1", "VUL-2"), held=items("VUL-7")))

    result = runner.invoke(cli.app, ["status", "--track", "vul", "--config", str(project)])
    lines = json_lines(result.stdout)

    assert result.exit_code == 0
    assert len(lines) == 1
    assert set(lines[0]) == {
        "ts",
        "level",
        "logger",
        "message",
        "track",
        "matched",
        "in_flight",
        "truncated",
    }
    assert lines[0]["message"] == "status"
    assert (lines[0]["track"], lines[0]["matched"], lines[0]["in_flight"]) == ("vul", 2, 1)
    assert "dry_run" not in lines[0], "status has no such mode"
    assert (source.queried, source.claimed_query) == ("project = VUL", "project = VUL")
    assert "Track vul" not in result.stdout, "the summary is prose; stdout stays JSON"


def test_status_reports_a_truncated_count_as_a_floor(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that stopped at the adapter's ceiling is not an exact total."""
    wire(
        monkeypatch,
        FakeSource(Matches(items("VUL-1", "VUL-2"), truncated=True), held=items("VUL-7")),
    )

    result = runner.invoke(cli.app, ["status", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0
    assert "  unclaimed: 2+" in plain(result.stderr)
    assert "  in flight: 1" in plain(result.stderr)
    assert last_record(result.stdout)["truncated"] is True


def test_a_dry_run_reports_a_truncated_count_as_a_floor(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire(monkeypatch, FakeSource(Matches(items("VUL-1", "VUL-2"), truncated=True)))

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--dry-run"]
    )

    assert result.exit_code == 0
    assert "2+ items matched" in plain(result.stderr)


def test_status_never_claims(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Asserted by the absence of the call: the injected source fails the test if asked."""
    wire(monkeypatch, NoClaimSource(items("VUL-1")))

    result = runner.invoke(cli.app, ["status", "--track", "vul", "--config", str(project)])

    assert result.exception is None
    assert result.exit_code == 0


def test_status_with_nothing_matching_reports_zeroes(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty backlog and no workers is a valid answer, not an error."""
    wire(monkeypatch, FakeSource([]))

    result = runner.invoke(cli.app, ["status", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0
    assert last_record(result.stdout)["matched"] == 0
    assert last_record(result.stdout)["in_flight"] == 0
    assert "  unclaimed: 0" in plain(result.stderr)
    assert "  in flight: 0" in plain(result.stderr)


def test_status_refuses_the_in_flight_count_of_a_claim_transition_track(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claimed issue has left the queued status; a count that misses it is not reported."""
    project.write_text(project.read_text() + 'claim_transition = "Start Progress"\n')
    searched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        searched.append(json.loads(request.content)["jql"])
        return httpx.Response(200, json={"issues": [{"key": "VUL-1", "fields": {}}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    real_build = sources.build
    monkeypatch.setattr(
        sources, "build", lambda track, _client=None, **kw: real_build(track, client, **kw)
    )
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")
    monkeypatch.setenv("JIRA_BOT_ACCOUNT_ID", "bot-account-id")

    result = runner.invoke(cli.app, ["status", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 1
    assert "claim_transition 'Start Progress'" in last_record(result.stdout)["message"]
    assert searched == ["project = VUL"], "only the queue was searched"
    assert "in flight:" not in plain(result.stderr)


def test_status_reports_an_unknown_track_on_both_streams(project: Path) -> None:
    result = runner.invoke(cli.app, ["status", "--track", "nope", "--config", str(project)])

    assert result.exit_code == 1
    assert "no track named 'nope'" in last_record(result.stdout)["message"]
    assert "✗ " in plain(result.stderr)


def test_status_help_lists_the_track_option() -> None:
    result = runner.invoke(cli.app, ["status", "--help"])

    assert result.exit_code == 0
    assert "--track" in plain(result.output)
    assert "--config" in plain(result.output)


# --- TINA_CONFIG, --model, per-track max_concurrency --------------------------


def test_tina_config_names_the_default_config_path(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(cli.CONFIG_VAR, str(project))
    monkeypatch.chdir(project.parent.parent)

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul"])

    assert result.exit_code == 0, result.stderr
    assert wired[1].enqueued == [("vul", "VUL-1")]


def test_config_flag_wins_over_tina_config(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(cli.CONFIG_VAR, "/nowhere/tina.toml")

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0, result.stderr


@pytest.fixture
def modelled(project: Path) -> Path:
    """The project with a harness that takes {model} and a track that sets one.

    The fake agent records the model it was handed as a fourth argument.
    """
    text = project.read_text()
    assert '"{prompt_file}", "{outcome_dir}"]' in text
    text = text.replace(
        '"{prompt_file}", "{outcome_dir}"]', '"{prompt_file}", "{outcome_dir}", "{model}"]'
    ).replace('result = "github:pr"', 'result = "github:pr"\nmodel = "own-model"')
    project.write_text(text)
    script = project.parent / "agent.py"
    script.write_text(AGENT + "pathlib.Path(sys.argv[2], 'model_seen').write_text(sys.argv[3])\n")
    return project


def test_model_overrides_the_tracks_own_for_one_run(
    modelled: Path, monkeypatch: pytest.MonkeyPatch, records: io.StringIO
) -> None:
    wire(monkeypatch, FakeSource(items("VUL-1")))
    seen: list[str | None] = []
    real = harness.run

    def spy(config, prompt, workdir, **kwargs):
        seen.append(kwargs.get("model"))
        return real(config, prompt, workdir, **kwargs)

    monkeypatch.setattr(harness, "run", spy)

    record = cli.run_item(config.load(modelled), "vul", "VUL-1", model="trial-model")

    assert record is not None
    assert seen == ["trial-model"]
    override = next(
        json.loads(r) for r in records.getvalue().splitlines() if '"model override"' in r
    )
    assert override["model"] == "trial-model" and override["own"] == "own-model"


def test_model_is_refused_when_the_harness_never_takes_one(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire(monkeypatch, FakeSource(items("VUL-1")))

    result = runner.invoke(
        cli.app,
        ["run", "--track", "vul", "--item", "VUL-1", "--config", str(project), "--model", "x"],
    )

    assert result.exit_code == 1
    assert "never references {model}" in plain(result.stderr)


def test_model_with_whitespace_is_refused(modelled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wire(monkeypatch, FakeSource(items("VUL-1")))

    result = runner.invoke(
        cli.app,
        ["run", "--track", "vul", "--item", "VUL-1", "--config", str(modelled), "--model", "a b"],
    )

    assert result.exit_code == 1
    assert "no whitespace" in plain(result.stderr)


def test_a_tracks_own_max_concurrency_is_the_ceiling(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    project.write_text(project.read_text() + "max_concurrency = 2\n")

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])
    record = next(r for r in json_lines(result.stdout) if r["message"] == "dispatching")

    assert result.exit_code == 0
    assert record["effective_limit"] == 2
    assert record["limit_origin"] == "track max_concurrency"
    assert [item for _, item in wired[1].enqueued] == ["VUL-1", "VUL-2"]


def test_a_tracks_own_cap_opts_out_of_the_control_files(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    project.write_text(project.read_text() + "max_concurrency = 3\n")
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 1")

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])
    record = next(r for r in json_lines(result.stdout) if r["message"] == "dispatching")

    assert record["effective_limit"] == 3
    assert record["limit_origin"] == "track max_concurrency"


def test_paused_still_stops_a_track_with_its_own_cap(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    project.write_text(project.read_text() + "max_concurrency = 3\n")
    monkeypatch.setenv("TINA_CONTROL_INLINE", "paused = true")

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 0
    assert wired[1].enqueued == []


def test_limit_still_lowers_a_tracks_own_cap(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    project.write_text(project.read_text() + "max_concurrency = 3\n")

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--config", str(project), "--limit", "1"]
    )
    record = next(r for r in json_lines(result.stdout) if r["message"] == "dispatching")

    assert record["effective_limit"] == 1
    assert record["limit_origin"] == "--limit"


def test_the_control_file_raises_the_cap_when_no_limit_is_given(
    project: Path, wired: tuple[FakeSource, FakeExecutor], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no --limit there is no caller's ceiling to lower; the control file
    is the only knob, and it sets the cap."""
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 2")

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])
    record = next(r for r in json_lines(result.stdout) if r["message"] == "dispatching")

    assert record["effective_limit"] == 2
    assert record["limit_origin"] == "max_concurrency"
    assert len(wired[1].enqueued) == 2


# --- the governor seam --------------------------------------------------------


class FakeGovernor:
    def __init__(self, cap: int | None, fail: bool = False) -> None:
        self._cap = cap
        self.fail = fail
        self.asked: list[tuple[str, int, int]] = []
        self.recorded: list[dict[str, int | str]] = []

    def cap(self, track: str, ceiling: int, in_flight: int) -> int | None:
        if self.fail:
            raise RuntimeError("metrics unavailable")
        self.asked.append((track, ceiling, in_flight))
        return self._cap

    def record(self, track: str, **facts: int) -> None:
        self.recorded.append({"track": track, **facts})


def test_a_governor_hears_of_the_workers_launched_before_one_failed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed local worker ends the cycle, but the governor still learns what it did."""
    exits = iter([0, 17])
    real_run = subprocess.run

    def worker(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return real_run([sys.executable, "-c", f"raise SystemExit({next(exits)})"], **kwargs)

    monkeypatch.setattr(executors.local.subprocess, "run", worker)
    governor = FakeGovernor(cap=None)

    with pytest.raises(executors.ExecutorError, match="item VUL-2 exited with code 17"):
        cli.dispatch_track(
            config.load(project),
            "vul",
            3,
            source=FakeSource(items("VUL-1", "VUL-2", "VUL-3")),
            executor=executors.LocalExecutor(project / "tina.toml"),
            governor=governor,
        )

    assert [facts["launched"] for facts in governor.recorded] == [1]


def test_a_governor_lowers_the_cap_and_learns_what_happened(
    project: Path, records: io.StringIO
) -> None:
    source = FakeSource(items("VUL-1", "VUL-2", "VUL-3"))
    executor = FakeExecutor(in_flight=["VUL-9"])
    governor = FakeGovernor(cap=2)
    project.write_text(project.read_text() + "max_concurrency = 5\n")

    cli.dispatch_track(
        config.load(project), "vul", source=source, executor=executor, governor=governor
    )

    assert governor.asked == [("vul", 5, 1)]
    assert [item for _, item in executor.enqueued] == ["VUL-1"], "cap 2 minus one in flight"
    assert governor.recorded == [
        {
            "track": "vul",
            "ceiling": 5,
            "cap": 2,
            "in_flight": 1,
            "budget": 1,
            "matched": 3,
            "launched": 1,
        }
    ]
    record = next(json.loads(r) for r in records.getvalue().splitlines() if '"dispatching"' in r)
    assert record["limit_origin"] == "governor"
    assert record["ceiling"] == 5


def test_a_governor_can_only_lower_the_ceiling(project: Path) -> None:
    source = FakeSource(items("VUL-1", "VUL-2", "VUL-3"))
    executor = FakeExecutor()
    governor = FakeGovernor(cap=50)

    cli.dispatch_track(
        config.load(project), "vul", source=source, executor=executor, governor=governor
    )

    assert len(executor.enqueued) == cli.DEFAULT_LIMIT
    assert governor.recorded[0]["cap"] == cli.DEFAULT_LIMIT


def test_a_broken_governor_degrades_to_the_ceiling(project: Path, records: io.StringIO) -> None:
    source = FakeSource(items("VUL-1", "VUL-2"))
    executor = FakeExecutor()
    governor = FakeGovernor(cap=0, fail=True)
    project.write_text(project.read_text() + "max_concurrency = 2\n")

    cli.dispatch_track(
        config.load(project), "vul", source=source, executor=executor, governor=governor
    )

    assert len(executor.enqueued) == 2
    assert "governor failed" in records.getvalue()
    assert governor.recorded, "record still runs; the governor gets to see the cycle"


@pytest.mark.parametrize(("governed", "launched"), [(0, 0), (1, 1), (None, 1)])
def test_a_governor_gates_a_sweep_and_learns_what_happened(
    sweep_project: Path, no_source: None, governed: int | None, launched: int
) -> None:
    """A sweep is a cycle like any other: asked before, told after (ADR-017)."""
    executor = FakeExecutor()
    governor = FakeGovernor(cap=governed)

    cli.dispatch_track(config.load(sweep_project), "reap", executor=executor, governor=governor)

    assert governor.asked == [("reap", 1, 0)]
    assert executor.enqueued == [("reap", None)] * launched
    assert governor.recorded == [
        {
            "track": "reap",
            "ceiling": 1,
            "cap": 1 if governed is None else governed,
            "in_flight": 0,
            "budget": launched,
            "matched": 0,
            "launched": launched,
        }
    ]


def test_a_governor_holding_a_sweep_is_named_in_the_record(
    sweep_project: Path, no_source: None, records: io.StringIO
) -> None:
    executor = FakeExecutor()

    cli.dispatch_track(
        config.load(sweep_project), "reap", executor=executor, governor=FakeGovernor(cap=0)
    )

    record = next(json.loads(r) for r in records.getvalue().splitlines() if '"dispatching"' in r)
    assert record["workers"] == 0
    assert record["limit_origin"] == "governor"
    assert (record["ceiling"], record["effective_limit"]) == (1, 0)


def test_a_governor_sees_a_sweep_already_in_flight(
    sweep_project: Path, no_source: None, records: io.StringIO
) -> None:
    executor = FakeExecutor(in_flight=[cli.SWEEP_ITEM])
    governor = FakeGovernor(cap=1)

    cli.dispatch_track(config.load(sweep_project), "reap", executor=executor, governor=governor)

    assert governor.asked == [("reap", 1, 1)]
    assert executor.enqueued == []
    assert governor.recorded[0] == {
        "track": "reap",
        "ceiling": 1,
        "cap": 1,
        "in_flight": 1,
        "budget": 0,
        "matched": 0,
        "launched": 0,
    }
    record = next(json.loads(r) for r in records.getvalue().splitlines() if '"dispatching"' in r)
    assert record["limit_origin"] == "in_flight"
    assert (record["ceiling"], record["effective_limit"]) == (1, 1)


def test_a_governor_cannot_lift_the_limit_exemption_or_the_one_worker_sweep(
    sweep_project: Path, no_source: None
) -> None:
    executor = FakeExecutor()
    governor = FakeGovernor(cap=50)

    cli.dispatch_track(
        config.load(sweep_project), "reap", limit=0, executor=executor, governor=governor
    )

    assert governor.asked == [("reap", 1, 0)], "--limit does not reach a sweep's ceiling"
    assert executor.enqueued == [("reap", None)]
    assert governor.recorded[0]["cap"] == 1


def test_a_governor_sees_a_sweep_held_by_the_control_file(
    sweep_project: Path, no_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 0")
    executor = FakeExecutor()
    governor = FakeGovernor(cap=1)

    cli.dispatch_track(config.load(sweep_project), "reap", executor=executor, governor=governor)

    assert governor.asked == [("reap", 0, 0)]
    assert executor.enqueued == []
    assert governor.recorded[0]["launched"] == 0


def test_a_negative_governor_cap_does_not_take_credit_for_a_human_hold(
    sweep_project: Path, no_source: None, records: io.StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 0")

    cli.dispatch_track(
        config.load(sweep_project), "reap", executor=FakeExecutor(), governor=FakeGovernor(cap=-1)
    )

    record = next(json.loads(r) for r in records.getvalue().splitlines() if '"dispatching"' in r)
    assert record["limit_origin"] == "max_concurrency"


def test_a_broken_governor_degrades_a_sweep_to_the_static_policy(
    sweep_project: Path, no_source: None, records: io.StringIO
) -> None:
    executor = FakeExecutor()
    governor = FakeGovernor(cap=0, fail=True)

    cli.dispatch_track(config.load(sweep_project), "reap", executor=executor, governor=governor)

    assert executor.enqueued == [("reap", None)]
    assert "governor failed" in records.getvalue()
    assert governor.recorded[0]["launched"] == 1


# --- several tracks in one dispatch call ----------------------------------------


SECOND_TRACK = """
[bug]
source = "jira"
query = "project = BUG"
track = "remediate"
"""


class BrokenSource(FakeSource):
    def query(self, q: str) -> list[WorkItem]:
        raise RuntimeError("tracker unreachable")


class StuckSource(FakeSource):
    """A tracker whose query hangs until released."""

    def __init__(self, items: list[WorkItem]) -> None:
        super().__init__(items)
        self.release = threading.Event()

    def query(self, q: str) -> list[WorkItem]:
        self.release.wait(5)
        return list(self.items)


@pytest.fixture
def two_tracks(project: Path) -> Path:
    project.write_text(project.read_text() + SECOND_TRACK)
    return project


def wire_by_track(monkeypatch: pytest.MonkeyPatch, by_track: dict[str, Source]) -> FakeExecutor:
    """Point `sources.build` at one fake per track name, and `executors.build`
    at one shared fake executor."""
    executor = FakeExecutor()
    monkeypatch.setattr(sources, "build", lambda track, client=None, **kw: by_track[track.name])
    monkeypatch.setattr(executors, "build", lambda config: executor)
    return executor


def test_a_failing_track_does_not_stop_the_next(
    two_tracks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = wire_by_track(
        monkeypatch, {"vul": BrokenSource(items("VUL-1")), "bug": FakeSource(items("BUG-1"))}
    )

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--track", "bug", "--config", str(two_tracks)]
    )

    assert result.exit_code == 1
    assert executor.enqueued == [("bug", "BUG-1")]
    failures = [line for line in json_lines(result.stdout) if line["level"] == "error"]
    assert [(line["track"], line["message"]) for line in failures] == [
        ("vul", "tracker unreachable")
    ]
    assert json_lines(result.stdout)[-1]["failed"] == ["vul"]


def test_a_disabled_or_unknown_track_is_isolated_too(
    two_tracks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_tracks.write_text(two_tracks.read_text() + "enabled = false\n")
    executor = wire_by_track(monkeypatch, {"vul": FakeSource(items("VUL-1"))})

    result = runner.invoke(
        cli.app,
        ["dispatch", "--track", "bug", "--track", "nope", "--track", "vul"]
        + ["--config", str(two_tracks)],
    )

    assert result.exit_code == 1
    assert executor.enqueued == [("vul", "VUL-1")]
    failures = {
        line["track"]: line["message"]
        for line in json_lines(result.stdout)
        if line["level"] == "error"
    }
    assert "disabled" in failures["bug"]
    assert "no track named 'nope'" in failures["nope"]


def test_several_healthy_tracks_exit_zero(
    two_tracks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = wire_by_track(
        monkeypatch, {"vul": FakeSource(items("VUL-1")), "bug": FakeSource(items("BUG-1"))}
    )

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--track", "bug", "--config", str(two_tracks)]
    )

    assert result.exit_code == 0, plain(result.stderr)
    assert sorted(executor.enqueued) == [("bug", "BUG-1"), ("vul", "VUL-1")]


def test_a_paused_multi_track_dispatch_builds_no_source(
    two_tracks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TINA_CONTROL_INLINE", "paused = true")
    executor = FakeExecutor()
    loads: list[object] = []
    real_load = control.load

    def counting_load(*args: Any, **kwargs: Any) -> control.LoadedPolicy:
        loads.append(args)
        return real_load(*args, **kwargs)

    def no_build(track: TrackConfig, client: object = None, **kw: object) -> Source:
        raise AssertionError("a paused dispatch must never build a source")

    monkeypatch.setattr(control, "load", counting_load)
    monkeypatch.setattr(sources, "build", no_build)
    monkeypatch.setattr(executors, "build", lambda config: executor)

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--track", "bug", "--config", str(two_tracks)]
    )

    assert result.exit_code == 0, plain(result.stderr)
    assert executor.enqueued == []
    assert len(loads) == 1, "the policy is read once per call"
    paused = [
        line["track"] for line in json_lines(result.stdout) if line["message"] == "dispatch paused"
    ]
    assert sorted(paused) == ["bug", "vul"]


def test_a_multi_track_dry_run_previews_each_track_and_enqueues_nothing(
    two_tracks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_track = {"vul": FakeSource(items("VUL-1")), "bug": FakeSource(items("BUG-1"))}
    monkeypatch.setattr(sources, "build", lambda track, client=None, **kw: by_track[track.name])

    def no_executor(config: Config) -> None:
        raise AssertionError("a dry run must never build an executor")

    monkeypatch.setattr(executors, "build", no_executor)

    result = runner.invoke(
        cli.app,
        ["dispatch", "--track", "vul", "--track", "bug", "--config", str(two_tracks), "--dry-run"],
    )

    assert result.exit_code == 0, plain(result.stderr)
    would = [
        (line["track"], line["item"])
        for line in json_lines(result.stdout)
        if line["message"] == "would enqueue"
    ]
    assert would == [("vul", "VUL-1"), ("bug", "BUG-1")], "one track at a time, in order"
    assert plain(result.stderr).count("Dry run") == 2


def test_a_track_past_its_deadline_is_counted_failed(
    two_tracks: Path, records: io.StringIO
) -> None:
    stuck, executor = StuckSource(items("VUL-1")), FakeExecutor()
    try:
        failed = cli.dispatch_tracks(
            config.load(two_tracks),
            ["vul", "bug"],
            sources={"vul": stuck, "bug": FakeSource(items("BUG-1"))},
            executor=executor,
            deadline=1.0,
        )
    finally:
        stuck.release.set()
    for thread in threading.enumerate():
        if thread.name == "dispatch-vul":
            thread.join(5)

    assert failed == ["vul"]
    assert executor.enqueued == [("bug", "BUG-1")], "the abandoned track enqueues nothing"
    assert "did not finish within 1s" in records.getvalue()


class SharedJob:
    """A Cloud Run job's executions and RunJob calls, as the executor sees them."""

    def __init__(self, live: list[tuple[str, str]]) -> None:
        self.parents: list[str] = []
        self.runs: list[Any] = []
        self.live = [
            SimpleNamespace(
                create_time=None,
                completion_time=None,
                template=SimpleNamespace(
                    containers=[SimpleNamespace(args=["run", "--track", t, "--item", i])]
                ),
            )
            for t, i in live
        ]

    def list_executions(self, parent: str) -> Iterator[Any]:
        self.parents.append(parent)
        return iter(self.live)

    def run_job(self, request: Any) -> None:
        self.runs.append(request)


def test_tracks_on_one_job_cost_one_listing_per_call(two_tracks: Path) -> None:
    two_tracks.write_text(
        two_tracks.read_text()
        + '\n[ops]\nsource = "jira"\nquery = "project = OPS"\ntrack = "remediate"\n'
    )
    job = SharedJob([("vul", "VUL-1"), ("bug", "BUG-9")])
    executor = CloudRunExecutor(
        CloudRunOptions(project="p", region="r", job="worker"),
        client=job,
        executions_client=job,
    )

    failed = cli.dispatch_tracks(
        config.load(two_tracks),
        ["vul", "bug", "ops"],
        sources={
            "vul": FakeSource(items("VUL-1", "VUL-2")),
            "bug": FakeSource(items("BUG-1")),
            "ops": FakeSource(items("OPS-1")),
        },
        executor=executor,
    )

    assert failed == []
    assert job.parents == ["projects/p/locations/r/jobs/worker"]
    launched = sorted(
        tuple(request.overrides.container_overrides[0].args[2:5:2]) for request in job.runs
    )
    assert launched == [("ops", "OPS-1")]


# --- fleet-wide bounds across the tracks of one call ------------------------------


class ByTrackExecutor(FakeExecutor):
    def __init__(self, in_flight: dict[str, list[str]]) -> None:
        super().__init__()
        self.by_track = in_flight

    def running(self, track: str) -> list[str]:
        return list(self.by_track.get(track, []))


FLEET = [f"t{n}" for n in range(5)]


@pytest.fixture
def fleet_project(project: Path) -> Path:
    project.write_text(
        project.read_text()
        + "".join(
            f'\n[{name}]\nsource = "jira"\nquery = "project = {name.upper()}"\n'
            'track = "remediate"\n'
            for name in FLEET
        )
    )
    return project


def dispatch_fleet(
    fleet_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    in_flight: int = 0,
    now: float = 0.0,
) -> ByTrackExecutor:
    monkeypatch.setenv("TINA_CONTROL_INLINE", policy)
    executor = ByTrackExecutor(
        {name: [f"{name}-live-{n}" for n in range(in_flight)] for name in FLEET}
    )
    failed = cli.dispatch_tracks(
        config.load(fleet_project),
        [name.upper() for name in FLEET],
        sources={name.upper(): FakeSource(items(f"{name}-1", f"{name}-2")) for name in FLEET},
        executor=executor,
        clock=lambda: now,
    )
    assert failed == []
    return executor


@pytest.mark.parametrize(
    ("policy", "in_flight", "launched", "bound"),
    [
        ("max_concurrency = 10", 0, 10, None),
        ("max_concurrency = 10\nmax_in_flight = 10", 4, 0, "max_in_flight"),
        ("max_concurrency = 10\nmax_in_flight = 23", 4, 3, "max_in_flight"),
        ("max_concurrency = 10\nmax_launches = 3", 0, 3, "max_launches"),
        ("max_concurrency = 10\nmax_in_flight = 4\nmax_launches = 3", 0, 3, "max_launches"),
        ("max_concurrency = 10\nmax_in_flight = 2\nmax_launches = 3", 0, 2, "max_in_flight"),
    ],
    ids=[
        "no-bounds",
        "fleet-full",
        "fleet-room",
        "launch-budget",
        "launches-tighter",
        "fleet-tighter",
    ],
)
def test_fleet_bounds_cap_the_whole_call(
    fleet_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    records: io.StringIO,
    policy: str,
    in_flight: int,
    launched: int,
    bound: str | None,
) -> None:
    executor = dispatch_fleet(fleet_project, monkeypatch, policy, in_flight)

    assert len(executor.enqueued) == launched
    assert len({track for track, _ in executor.enqueued}) == min(launched, len(FLEET))
    origins = {
        line["track"]: line["limit_origin"]
        for line in json_lines(records.getvalue())
        if line["message"] == "dispatching"
    }
    per_track = {name: [t for t, _ in executor.enqueued].count(name) for name in FLEET}
    short = {name for name, count in per_track.items() if count < 2}
    assert {track for track, origin in origins.items() if origin == bound} == (
        short if bound else set()
    )


class FailingCountExecutor(ByTrackExecutor):
    def running(self, track: str) -> list[str]:
        if track == "t0":
            raise TinaError("listing denied")
        return super().running(track)


@pytest.mark.parametrize(
    ("policy", "broken", "launched"),
    [
        ("max_concurrency = 10\nmax_in_flight = 10", "query", 0),
        ("max_concurrency = 10\nmax_in_flight = 14", "query", 4),
        ("max_concurrency = 10\nmax_in_flight = 100", "count", 0),
        ("max_concurrency = 10", "count", 8),
    ],
    ids=["failed-query-still-counts", "failed-query-room", "unknown-count-fails-closed", "no-cap"],
)
def test_a_failed_track_still_occupies_the_fleet(
    fleet_project: Path, monkeypatch: pytest.MonkeyPatch, policy: str, broken: str, launched: int
) -> None:
    monkeypatch.setenv("TINA_CONTROL_INLINE", policy)
    live = {"t0": [f"t0-live-{n}" for n in range(10)]}
    executor = (FailingCountExecutor if broken == "count" else ByTrackExecutor)(live)
    sources_by_track: dict[str, Source] = {
        name: FakeSource(items(f"{name}-1", f"{name}-2")) for name in FLEET
    }
    if broken == "query":
        sources_by_track["t0"] = BrokenSource([])

    failed = cli.dispatch_tracks(
        config.load(fleet_project), FLEET, sources=sources_by_track, executor=executor
    )

    assert failed == ["t0"]
    assert len(executor.enqueued) == launched


def test_one_track_named_in_two_casings_dispatches_once(
    two_tracks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_concurrency = 5\nmax_launches = 1")
    executor = wire_by_track(monkeypatch, {"vul": FakeSource(items("VUL-1", "VUL-2"))})

    result = runner.invoke(
        cli.app, ["dispatch", "--track", "vul", "--track", "VUL", "--config", str(two_tracks)]
    )

    assert result.exit_code == 0, plain(result.stderr)
    assert executor.enqueued == [("vul", "VUL-1")]


def test_the_starting_track_rotates_between_calls(
    fleet_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = dispatch_fleet(fleet_project, monkeypatch, "max_launches = 1", now=0.0)
    second = dispatch_fleet(fleet_project, monkeypatch, "max_launches = 1", now=60.0)

    assert first.enqueued[0][0] != second.enqueued[0][0]


def test_the_fleet_cap_applies_to_a_track_with_its_own_cap(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.write_text(project.read_text() + "max_concurrency = 5\n")
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_in_flight = 3")
    executor = FakeExecutor(in_flight=["VUL-9"])

    cli.dispatch_track(
        config.load(project),
        "vul",
        source=FakeSource(items("VUL-1", "VUL-2", "VUL-3")),
        executor=executor,
    )

    assert executor.enqueued == [("vul", "VUL-1"), ("vul", "VUL-2")]


def test_a_sweep_waits_when_the_fleet_is_full(
    sweep_project: Path, monkeypatch: pytest.MonkeyPatch, records: io.StringIO
) -> None:
    monkeypatch.setenv("TINA_CONTROL_INLINE", "max_launches = 0")
    executor = FakeExecutor()

    cli.dispatch_track(config.load(sweep_project), "reap", executor=executor)

    assert executor.enqueued == []
    (record,) = [
        line for line in json_lines(records.getvalue()) if line["message"] == "dispatching"
    ]
    assert (record["workers"], record["limit_origin"]) == (0, "max_launches")


def test_dispatch_paces_the_query_by_source(project: Path) -> None:
    paced: list[str] = []

    cli.dispatch_track(
        config.load(project),
        "vul",
        source=FakeSource(items("VUL-1")),
        executor=FakeExecutor(),
        pace=paced.append,
    )

    assert paced == ["jira"]


def test_a_track_past_its_deadline_enqueues_nothing_even_before_it_is_noticed(
    project: Path,
) -> None:
    executor = FakeExecutor()
    late = cli._Cancellable(config.load(project), executor, lambda: True)

    with pytest.raises(TinaError, match="passed its deadline"):
        late.enqueue("vul", "VUL-1")

    assert executor.enqueued == []


def test_the_pacer_spaces_calls_to_one_source() -> None:
    now = [100.0]
    slept: list[float] = []
    pacer = cli._Pacer({"github": 2.0}, clock=lambda: now[0], sleep=slept.append)

    pacer.wait("github")
    pacer.wait("github")
    pacer.wait("jira")
    pacer.wait("github")
    now[0] = 110.0
    pacer.wait("github")

    assert slept == [2.0, 4.0], "jira is unpaced; a later call after the gap waits for nothing"


# --- introspection and admission commands -----------------------------------


def test_tracks_lists_names_and_disabled_state(project: Path) -> None:
    project.write_text(project.read_text() + '\n[audit]\nmode = "sweep"\nenabled = false\n')

    result = runner.invoke(cli.app, ["tracks", "--config", str(project)])

    assert result.exit_code == 0
    assert result.stdout == "audit (disabled)\nvul\n"


def test_tracks_json_is_machine_readable(project: Path) -> None:
    result = runner.invoke(cli.app, ["tracks", "--config", str(project), "--format", "json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["tracks"]["vul"]["source"] == "jira"


def test_tracks_reports_a_bad_config(tmp_path: Path) -> None:
    path = tmp_path / "tina.toml"
    path.write_text("harness = [")

    result = runner.invoke(cli.app, ["tracks", "--config", str(path)])

    assert result.exit_code == 1
    assert "invalid TOML" in plain(result.stderr)


def test_config_options_needs_no_config() -> None:
    result = runner.invoke(cli.app, ["config-options"])

    assert result.exit_code == 0
    assert "on_failure (" in result.stdout
    assert "max_concurrency (" in result.stdout


def test_dispatch_refuses_a_track_renamed_onto_another(
    project: Path, wired: tuple[FakeSource, FakeExecutor]
) -> None:
    """A [vul] table claiming name = "audit" would enqueue workers for [audit]."""
    text = project.read_text().replace('track = "remediate"', 'track = "remediate"\nname = "audit"')
    project.write_text(text + '\n[audit]\nsource = "jira"\nquery = "project = AUD"\n')
    _, executor = wired

    result = runner.invoke(cli.app, ["dispatch", "--track", "vul", "--config", str(project)])

    assert result.exit_code == 1
    assert "name 'audit'" in plain(result.stderr)
    assert executor.enqueued == []


def test_config_options_markdown_and_json() -> None:
    md = runner.invoke(cli.app, ["config-options", "--format", "markdown"])
    js = runner.invoke(cli.app, ["config-options", "--format", "json"])

    assert md.stdout.startswith("| Key |")
    assert json.loads(js.stdout)["title"] == "TrackConfig"


def test_validate_passes_a_conforming_project(project: Path) -> None:
    (project.parent / "tracks" / "remediate" / "SKILL.md").write_text(
        "---\nname: remediate\ndescription: Remediate the vulnerability.\n---\n\n# Remediate\n"
    )

    result = runner.invoke(cli.app, ["validate", "--config", str(project)])

    assert result.exit_code == 0, result.stderr
    assert "1 track(s) conform" in plain(result.stderr)
    assert json_lines(result.stdout)[-1]["message"] == "validated"


def test_validate_fails_on_a_broken_skill(project: Path) -> None:
    result = runner.invoke(cli.app, ["validate", "--config", str(project)])

    assert result.exit_code == 1
    assert "missing or unterminated YAML frontmatter" in plain(result.stderr)


def test_doctor_reports_each_probe_and_exits_on_a_failure(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Probe(FakeSource):
        def login(self) -> str:
            return "acting-bot"

    wire(monkeypatch, Probe(items("VUL-1")))

    result = runner.invoke(cli.app, ["doctor", "--config", str(project), "--skip-models"])
    err = plain(result.stderr)

    assert "✓ config loads" in err
    assert "✓ [vul] jira credentials — acting as acting-bot" in err
    assert "✓ [vul] query — 1 item(s) match now" in err
    assert result.exit_code == 0, err


def test_doctor_fails_when_a_probe_fails(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Refusing(FakeSource):
        def login(self) -> str:
            raise sources.base.SourceError("jira: 401", fix="Rotate the token.")

    wire(monkeypatch, Refusing(items("VUL-1")))

    result = runner.invoke(cli.app, ["doctor", "--config", str(project), "--skip-models"])

    assert result.exit_code == 1
    assert "✗ [vul] jira credentials — jira: 401 Rotate the token." in plain(result.stderr)


def test_a_model_override_must_be_in_the_models_list(
    modelled: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The override skips the track's choice, not the deployment's list."""
    modelled.write_text(
        modelled.read_text().replace('harness = "fake"', 'harness = "fake"\nmodels = ["own-model"]')
    )
    wire(monkeypatch, FakeSource(items("VUL-1")))

    refused = runner.invoke(
        cli.app,
        ["run", "--track", "vul", "--item", "VUL-1", "--config", str(modelled), "--model", "trial"],
    )
    assert refused.exit_code == 1
    assert "'trial' is not in `models`" in plain(refused.stderr)

    record = cli.run_item(config.load(modelled), "vul", "VUL-1", model="own-model")
    assert record is not None


def test_run_records_outcome_and_attempts_block_when_connector_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connector faulting during verify_artifact and annotate still records the run and blocks."""
    root = Path(__file__).resolve().parents[2]
    events_file = tmp_path / "events.log"
    script = tmp_path / "agent.py"
    script.write_text(
        "import json, pathlib, sys\n"
        'payload = {"outcome": "resolved", "details": "opened PR", '
        '"artifacts": [{"kind": "github:pr", "url": "https://fake.test/F-1"}]}\n'
        'pathlib.Path(sys.argv[2], "outcome.json").write_text(json.dumps(payload))\n'
    )
    track = tmp_path / "tracks" / "fake"
    track.mkdir(parents=True)
    (track / "SKILL.md").write_text("# Fake track\n")

    cfg = tmp_path / "tina.toml"
    cfg.write_text(
        f'harness = "fake"\n'
        f'tracks_dir = "tracks"\n\n'
        f"[harnesses.fake]\n"
        f'command = ["{sys.executable}", "{script}", "{{prompt_file}}", "{{outcome_dir}}"]\n\n'
        f"[sources.fake]\n"
        f'command = ["{sys.executable}", "-m", "tests.fakes.connector"]\n\n'
        f"[bug]\n"
        f'source = "fake"\n'
        f'track = "fake"\n'
        f'on_failure = "annotate"\n\n'
        f"[bug.options]\n"
        f"items = 1\n"
        f"fail_verify = true\n"
        f"fail_annotate = true\n"
        f"events_file = {json.dumps(str(events_file))}\n"
    )

    built: list[Any] = []
    real_build = sources.build

    def tracking_build(
        track_cfg: TrackConfig,
        client: httpx.Client | None = None,
        config: Config | None = None,
    ) -> Source:
        src = real_build(track_cfg, client=client, config=config)
        built.append(src)
        return src

    monkeypatch.setattr(sources, "build", tracking_build)
    try:
        result = runner.invoke(
            cli.app,
            ["run", "--track", "bug", "--item", "F-1", "--config", str(cfg)],
            env={"PYTHONPATH": str(root)},
        )
    finally:
        for src in built:
            close = getattr(src, "close", None)
            if callable(close):
                close()

    assert result.exit_code == 0, plain(result.stderr)
    lines = json_lines(result.stdout)
    messages = [line["message"] for line in lines]
    assert "artifact unreachable" in messages
    assert "run complete" in messages
    assert "annotate failed" in messages
    assert messages.index("run complete") < messages.index("annotate failed")

    record = next(line for line in lines if line["message"] == "run complete")
    assert record["report"]["outcome"] == OutcomeStatus.RESOLVED
    assert record["report"]["verified"] is False
    assert record["effective_status"] == OutcomeStatus.NEEDS_HUMAN
    assert events_file.read_text(encoding="utf-8").splitlines() == [
        "verify:https://fake.test/F-1",
        "annotate:F-1",
        "block:F-1",
    ]


def test_a_jira_claim_lost_to_a_person_starts_no_harness(project: Path) -> None:
    """A person assigns the issue between the claim's read and its write.

    The real Jira adapter over fake HTTP: Jira's assignee write is
    unconditional, so the bot's lands on top. The worker hands the issue back
    and exits no_action_needed without running the agent.
    """
    from tina.sources.jira import JiraSource

    state: dict[str, Any] = {"assignee": None, "history": []}

    def assign(author: str, account: str) -> None:
        state["history"].append(
            {
                "id": str(len(state["history"])),
                "author": {"accountId": author},
                "items": [{"fieldId": "assignee", "from": state["assignee"], "to": account}],
            }
        )
        state["assignee"] = account

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PUT":
            if state["assignee"] is None:
                assign("person", "person")
            assign("bot", json.loads(request.content)["accountId"])
            return httpx.Response(204)
        if path.endswith("/changelog"):
            history = state["history"]
            return httpx.Response(200, json={"total": len(history), "values": history})
        holder = {"accountId": state["assignee"]} if state["assignee"] else None
        body = {"key": "VUL-1", "fields": {"summary": "VUL-1", "assignee": holder}}
        if path.endswith("/search/jql"):
            return httpx.Response(200, json={"issues": [body]})
        return httpx.Response(200, json=body)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the losing worker must not start the harness")

    jira = JiraSource(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://acme.atlassian.net",
        bot_account_id="bot",
    )
    record = cli.run_item(
        config.load(project),
        "vul",
        "VUL-1",
        source=jira,
        runner=forbidden,
        capture=forbidden,
        verifier=forbidden,
    )

    assert record is not None
    assert record.effective_status == OutcomeStatus.NO_ACTION_NEEDED
    assert state["assignee"] == "person"


# --- path overrides reach the worker a real executor spawns -----------------

# Each tier names its own tracks and artifacts directories, each holding a
# different skill, so the prompt the worker built says which tier it obeyed.
TIERS = ("file", "env", "library")


def tiered_sweep_project(root: Path) -> Path:
    """A sweep config whose file tier conflicts with every other tier."""
    script = root / "agent.py"
    script.write_text(
        "import pathlib, sys\n"
        "prompt = pathlib.Path(sys.argv[1]).read_text()\n"
        "pathlib.Path(sys.argv[3], 'prompt.md').write_text(prompt)\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text("
        '\'{"outcome": "no_action_needed", "details": "none"}\')\n'
    )
    for tier in TIERS:
        skill = root / f"{tier}-tracks" / "reap"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"# Reap from the {tier} tier\n")
    path = root / "tina.toml"
    path.write_text(
        SWEEP_CONFIG.format(python=sys.executable, script=script)
        .replace(
            'tracks_dir = "tracks"', 'tracks_dir = "file-tracks"\nartifacts_dir = "file-artifacts"'
        )
        .replace('"{outcome_dir}"]', '"{outcome_dir}", "{session_dir}"]')
    )
    return path


@pytest.mark.parametrize("winner", TIERS)
def test_a_local_worker_obeys_the_dispatchers_effective_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winner: str
) -> None:
    """A real `tina run` subprocess: skill and artifact destination both come
    from the tier that won in the dispatcher — library over env over file."""
    path = tiered_sweep_project(tmp_path)
    overrides: dict[str, Any] = {}
    if winner in ("env", "library"):
        monkeypatch.setenv(config.TRACKS_DIR_VAR, "env-tracks")
        monkeypatch.setenv(config.ARTIFACTS_DIR_VAR, "env-artifacts")
    if winner == "library":
        overrides = {"tracks_dir": "library-tracks", "artifacts_dir": "library-artifacts"}

    cli.dispatch_track(config.load(path, **overrides), "reap")

    captured = [p.relative_to(tmp_path) for p in tmp_path.glob("*-artifacts/sweep/prompt.md")]
    assert captured == [Path(f"{winner}-artifacts/sweep/prompt.md")]
    assert f"# Reap from the {winner} tier" in (tmp_path / captured[0]).read_text()
