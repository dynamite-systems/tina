from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tina import harness
from tina.config import ArgvTemplate, HarnessConfig, HarnessRetry, load
from tina.models import OutcomeStatus


def script(tmp_path: Path, body: str) -> Path:
    """A fake harness: a Python one-liner run through the configured argv."""
    path = tmp_path / "fake_harness.py"
    path.write_text(body)
    return path


def config(*args: str) -> HarnessConfig:
    return HarnessConfig(name="fake", command=ArgvTemplate(args=list(args)))


def test_run_reads_the_outcome_the_agent_wrote(tmp_path: Path) -> None:
    fake = script(
        tmp_path,
        "import pathlib, sys\n"
        "prompt = pathlib.Path(sys.argv[1]).read_text()\n"
        "assert 'do the thing' in prompt\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text(\n"
        '    \'{"outcome": "resolved", "details": "opened a PR",'
        ' "artifacts": [{"kind": "github:pr", "url": "https://example.test/pr/1"}]}\'\n'
        ")\n",
    )
    workdir = tmp_path / "run"

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"),
        "do the thing",
        workdir,
    )

    assert result.exit_code == 0
    assert result.report.outcome is OutcomeStatus.RESOLVED
    assert str(result.report.artifacts[0].url) == "https://example.test/pr/1"
    assert (workdir / "prompt.md").read_text() == "do the thing"


def test_harness_stdout_is_never_parsed(tmp_path: Path) -> None:
    """A harness that prints a perfectly good outcome but writes no file has failed."""
    fake = script(tmp_path, 'print(\'{"outcome": "resolved"}\')\n')

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"),
        "prompt",
        tmp_path / "run",
    )

    assert result.report.outcome is OutcomeStatus.FAILED


def test_missing_binary_is_reported_not_raised(tmp_path: Path) -> None:
    result = harness.run(config("tina-no-such-binary", "{prompt_file}"), "prompt", tmp_path / "run")

    assert result.report.outcome is OutcomeStatus.FAILED
    assert "could not start harness" in result.report.details


def test_timeout_is_reported(tmp_path: Path) -> None:
    fake = script(tmp_path, "import time\ntime.sleep(30)\n")

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"),
        "prompt",
        tmp_path / "run",
        timeout=0.3,
    )

    assert result.report.outcome is OutcomeStatus.FAILED
    assert "timed out" in result.report.details
    assert result.exit_code is None


def test_read_outcome_missing_file_after_clean_exit(tmp_path: Path) -> None:
    report = harness.read_outcome(tmp_path / "outcome.json", exit_code=0)

    assert report.outcome is OutcomeStatus.FAILED
    assert report.details == "agent exited without writing outcome.json"


def test_read_outcome_missing_file_after_crash(tmp_path: Path) -> None:
    report = harness.read_outcome(tmp_path / "outcome.json", exit_code=137)

    assert report.outcome is OutcomeStatus.FAILED
    assert "137" in report.details


@pytest.mark.parametrize(
    "content",
    ["not json at all", json.dumps({"outcome": "half-done"}), json.dumps(["a", "list"])],
)
def test_read_outcome_rejects_unusable_files(tmp_path: Path, content: str) -> None:
    path = tmp_path / "outcome.json"
    path.write_text(content)

    report = harness.read_outcome(path, exit_code=0)

    assert report.outcome is OutcomeStatus.FAILED
    assert "invalid outcome.json" in report.details


def test_default_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TINA_HARNESS_TIMEOUT", "12")
    assert harness.default_timeout() == 12.0

    monkeypatch.setenv("TINA_HARNESS_TIMEOUT", "soon")
    assert harness.default_timeout() == harness.DEFAULT_TIMEOUT


def test_track_env_is_merged_over_the_inherited_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subprocess sees both; tina's own environment is never touched."""
    monkeypatch.setenv("INHERITED_VAR", "from-parent")
    fake = script(
        tmp_path,
        "import json, os, pathlib, sys\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text(json.dumps({\n"
        "    'outcome': 'resolved',\n"
        "    'details': os.environ['TRACK_VAR'] + '/' + os.environ['INHERITED_VAR'],\n"
        "}))\n",
    )

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"),
        "prompt",
        tmp_path / "run",
        env={"TRACK_VAR": "from-track"},
    )

    assert result.report.details == "from-track/from-parent"
    assert "TRACK_VAR" not in os.environ, "merged for the subprocess only"


def test_no_track_env_inherits_the_environment_untouched(tmp_path: Path) -> None:
    fake = script(
        tmp_path,
        "import json, os, pathlib, sys\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text(json.dumps({\n"
        "    'outcome': 'resolved', 'details': str('PATH' in os.environ),\n"
        "}))\n",
    )

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"),
        "prompt",
        tmp_path / "run",
    )

    assert result.report.details == "True"


@pytest.mark.parametrize("track_env", [None, {}, {"TRACK_VAR": "from-track"}])
def test_the_harness_env_names_the_outcome_path_and_inherits_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, track_env: dict[str, str] | None
) -> None:
    monkeypatch.setenv("INHERITED_VAR", "from-parent")
    fake = script(
        tmp_path,
        "import json, os, pathlib, sys\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text(json.dumps({\n"
        "    'outcome': 'resolved',\n"
        "    'details': json.dumps({name: os.environ.get(name) for name in\n"
        "        ('TINA_OUTCOME_PATH', 'INHERITED_VAR', 'TRACK_VAR')}),\n"
        "}))\n",
    )
    workdir = tmp_path / "run"

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"),
        "prompt",
        workdir,
        env=track_env,
    )

    assert json.loads(result.report.details) == {
        "TINA_OUTCOME_PATH": str(workdir / "outcome.json"),
        "INHERITED_VAR": "from-parent",
        "TRACK_VAR": (track_env or {}).get("TRACK_VAR"),
    }
    assert harness.OUTCOME_PATH_VAR not in os.environ, "set for the subprocess only"


WRITES_FROM_ELSEWHERE = (
    'cd "$1" && printf \'%s\' \'{"outcome": "resolved", "details": "done"}\' > TARGET'
)


@pytest.mark.parametrize(
    ("target", "outcome", "details"),
    [
        ('"$TINA_OUTCOME_PATH"', OutcomeStatus.RESOLVED, "done"),
        ("outcome.json", OutcomeStatus.FAILED, "agent exited without writing outcome.json"),
    ],
)
def test_an_agent_that_cds_away_still_reports_through_the_outcome_path_var(
    tmp_path: Path, target: str, outcome: OutcomeStatus, details: str
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    command = WRITES_FROM_ELSEWHERE.replace("TARGET", target)

    result = harness.run(
        config("sh", "-c", command, "{prompt_file}", str(elsewhere)),
        "prompt",
        tmp_path / "run",
    )

    assert result.exit_code == 0
    assert result.report.outcome is outcome
    assert result.report.details == details


@pytest.mark.parametrize(
    ("target", "ok"), [('"$TINA_OUTCOME_PATH"', True), ("outcome.json", False)]
)
def test_a_probe_names_the_outcome_path_var_and_sets_it(
    tmp_path: Path, target: str, ok: bool
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    command = 'grep -qF \'"$TINA_OUTCOME_PATH"\' "$0" && ' + WRITES_FROM_ELSEWHERE.replace(
        "TARGET", target
    )

    result = harness.probe(
        config("sh", "-c", command, "{prompt_file}", str(elsewhere)), model=None, timeout=10
    )

    assert result.ok is ok


def test_a_session_dir_is_created_and_substituted(tmp_path: Path) -> None:
    """The harness writes whatever it writes there; tina only provides the path."""
    fake = script(
        tmp_path,
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[3], 'transcript.jsonl').write_text('turn one\\n')\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text('{\"outcome\": \"resolved\"}')\n",
    )
    workdir = tmp_path / "run"

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}", "{session_dir}"),
        "prompt",
        workdir,
    )

    assert result.session_dir is not None
    assert result.session_dir.is_dir(), "fresh and ready before the harness starts"
    assert (result.session_dir / "transcript.jsonl").read_text() == "turn one\n"


def test_no_session_dir_reference_creates_no_directory(tmp_path: Path) -> None:
    fake = script(
        tmp_path,
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text('{\"outcome\": \"resolved\"}')\n",
    )
    workdir = tmp_path / "run"

    result = harness.run(
        config(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"), "prompt", workdir
    )

    assert result.session_dir is None
    assert not (workdir / harness.SESSION_DIR).exists()


def test_capture_copies_the_session_contents_under_the_item(tmp_path: Path) -> None:
    session = tmp_path / "session"
    (session / "sub").mkdir(parents=True)
    (session / "transcript.jsonl").write_text("turn one\n")
    (session / "sub" / "cost.json").write_text("{}")
    artifacts = tmp_path / "artifacts"

    harness.capture(session, artifacts, "VUL-1")

    assert (artifacts / "VUL-1" / "transcript.jsonl").read_text() == "turn one\n"
    assert (artifacts / "VUL-1" / "sub" / "cost.json").read_text() == "{}"


def test_capture_without_an_artifacts_dir_copies_nothing_and_warns_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    session = tmp_path / "session"
    session.mkdir()
    (session / "transcript.jsonl").write_text("turn one\n")

    harness.capture(session, None, "VUL-1")

    assert caplog.records == []


def test_capture_without_a_session_dir_copies_nothing_and_warns_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    harness.capture(None, tmp_path / "artifacts", "VUL-1")

    assert caplog.records == []
    assert not (tmp_path / "artifacts").exists()


def test_a_capture_failure_is_logged_and_never_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Best-effort: the evidence is lost, the run is not."""
    session = tmp_path / "session"
    session.mkdir()

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("bucket mount went away")

    monkeypatch.setattr(harness.shutil, "copytree", boom)

    harness.capture(session, tmp_path / "artifacts", "VUL-1")

    assert any("artifact capture failed" in record.message for record in caplog.records)


def test_a_bogus_artifact_url_is_a_broken_report(tmp_path: Path) -> None:
    """`"url": "TBD"` is not an artifact that 404s — it is an invalid report."""
    path = tmp_path / "outcome.json"
    path.write_text(
        json.dumps({"outcome": "resolved", "artifacts": [{"kind": "pr", "url": "TBD"}]})
    )

    report = harness.read_outcome(path, exit_code=0)

    assert report.outcome is OutcomeStatus.FAILED
    assert "invalid outcome.json" in report.details


# --- retry rules -------------------------------------------------------------


def retrying(*args: str, rules: list[dict[str, Any]]) -> HarnessConfig:
    return HarnessConfig(
        name="fake",
        command=ArgvTemplate(args=list(args)),
        retry=[HarnessRetry.model_validate(rule) for rule in rules],
    )


def test_a_marked_failure_is_retried_and_the_agent_eventually_succeeds(tmp_path: Path) -> None:
    """The fake fails with the marker until a counter file says it has been run
    twice, then writes the outcome. The retry ladder has to be spent for the run
    to end resolved."""
    counter = tmp_path / "attempts"
    fake = script(
        tmp_path,
        "import pathlib, sys\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        "n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        "if n < 3:\n"
        "    print('provider said: overloaded_error, try later')\n"
        "    sys.exit(1)\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text("
        '\'{"outcome": "resolved", "details": "third time lucky"}\')\n',
    )
    waits: list[float] = []

    result = harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[{"markers": ["overloaded_error"], "waits": [30, 120], "reason": "capacity"}],
        ),
        "go",
        tmp_path / "run",
        sleep=waits.append,
    )

    assert result.exit_code == 0
    assert result.report.outcome is OutcomeStatus.RESOLVED
    assert waits == [30.0, 120.0], "one wait per retry, in ladder order"
    assert counter.read_text() == "3"


def test_the_ladder_runs_out_and_the_failure_stands(tmp_path: Path) -> None:
    fake = script(tmp_path, "print('RESOURCE_EXHAUSTED'); raise SystemExit(2)")
    waits: list[float] = []

    result = harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[{"markers": ["RESOURCE_EXHAUSTED"], "waits": [1]}],
        ),
        "go",
        tmp_path / "run",
        sleep=waits.append,
    )

    assert result.exit_code == 2
    assert result.report.outcome is OutcomeStatus.FAILED
    assert waits == [1.0]


def test_an_unmarked_failure_is_not_retried(tmp_path: Path) -> None:
    fake = script(tmp_path, "print('something else entirely'); raise SystemExit(1)")
    waits: list[float] = []

    result = harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[{"markers": ["overloaded_error"], "waits": [30]}],
        ),
        "go",
        tmp_path / "run",
        sleep=waits.append,
    )

    assert result.exit_code == 1
    assert waits == []


def test_the_first_matching_rule_in_config_order_wins(tmp_path: Path) -> None:
    """A quota line also carries the capacity marker; the specific rule, listed
    first, decides the wait."""
    fake = script(
        tmp_path,
        "print('Quota exceeded for the model API: RESOURCE_EXHAUSTED')\nraise SystemExit(1)",
    )
    waits: list[float] = []

    harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[
                {"markers": ["Quota exceeded"], "waits": [60]},
                {"markers": ["RESOURCE_EXHAUSTED"], "waits": [5]},
            ],
        ),
        "go",
        tmp_path / "run",
        sleep=waits.append,
    )

    assert waits == [60.0]


def test_relayed_output_lands_on_stderr(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    fake = script(tmp_path, "print('agent says hello'); raise SystemExit(0)")

    harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[{"markers": ["never"], "waits": [1]}],
        ),
        "go",
        tmp_path / "run",
    )

    out, err = capfd.readouterr()
    assert "agent says hello" in err
    assert "agent says hello" not in out, "stdout is Tina's JSON records"


def test_unrelayed_output_also_lands_on_stderr(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    fake = script(tmp_path, "print('agent says hello'); raise SystemExit(0)")

    harness.run(
        retrying(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}", rules=[]),
        "go",
        tmp_path / "run",
    )

    out, err = capfd.readouterr()
    assert "agent says hello" in err
    assert "agent says hello" not in out, "stdout is Tina's JSON records"


def test_a_loaded_zero_wait_reaches_the_real_sleep(tmp_path: Path) -> None:
    """A ladder loaded from TOML retries through time.sleep; zero is a valid
    wait, and a wait sleep rejects never gets this far (see test_config)."""
    counter = tmp_path / "attempts"
    fake = script(
        tmp_path,
        "import pathlib\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        "counter.write_text(str(int(counter.read_text()) + 1 if counter.exists() else 1))\n"
        "print('RESOURCE_EXHAUSTED')\n"
        "raise SystemExit(3)\n",
    )
    command = json.dumps([sys.executable, str(fake), "{prompt_file}", "{outcome_dir}"])
    path = tmp_path / "tina.toml"
    path.write_text(
        'harness = "fake"\n\n'
        "[harnesses.fake]\n"
        f"command = {command}\n"
        'retry = [{ markers = ["RESOURCE_EXHAUSTED"], waits = [0, 0.01] }]\n\n'
        '[vul]\nsource = "jira"\nquery = "project = VUL"\n'
    )

    result = harness.run(load(path).harness_config(), "go", tmp_path / "run")

    assert result.exit_code == 3
    assert result.report.outcome is OutcomeStatus.FAILED
    assert counter.read_text() == "3", "the first run plus one retry per wait"


# --- the deadline while relaying ----------------------------------------------

#: Rules that never match: they only switch the run onto the relaying path.
RELAY = [{"markers": ["never-printed"], "waits": [1]}]


def pid_file_script(tmp_path: Path, body: str) -> tuple[Path, Path]:
    """A fake that records its pid, then runs `body` — so a test can check the
    process was reaped rather than left running."""
    pid_file = tmp_path / "pid"
    fake = script(
        tmp_path,
        "import os, pathlib, sys, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n" + body,
    )
    return fake, pid_file


def assert_reaped(pid_file: Path) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.parametrize(
    ("name", "body"),
    [
        (
            "continuous output",
            "end = time.time() + 30\n"
            "while time.time() < end:\n    print('still working', flush=True)\n",
        ),
        ("no output", "time.sleep(30)\n"),
        ("a partial line", "sys.stdout.write('half a line'); sys.stdout.flush(); time.sleep(30)\n"),
    ],
)
def test_a_relayed_run_is_stopped_at_its_deadline(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], name: str, body: str
) -> None:
    """Reading the output must not outlive the deadline, whatever the harness
    does with its stdout — the run holds a claim while it lasts."""
    fake, pid_file = pid_file_script(tmp_path, body)

    started = time.monotonic()
    result = harness.run(
        retrying(sys.executable, str(fake), "{prompt_file}", "{outcome_dir}", rules=RELAY),
        "go",
        tmp_path / "run",
        timeout=0.5,
    )

    assert time.monotonic() - started < 10, f"{name}: the deadline was not enforced"
    assert result.report.outcome is OutcomeStatus.FAILED
    assert "timed out after 0.5s" in result.report.details
    assert result.exit_code is None
    assert_reaped(pid_file)
    if name == "a partial line":
        assert "half a line" in capfd.readouterr().err, "output before the deadline is relayed"


def test_the_deadline_covers_the_whole_retry_sequence(tmp_path: Path) -> None:
    """Every attempt fails with the marker; the ladder is long enough to run for
    minutes, so only a deadline across attempts stops it."""
    fake = script(
        tmp_path, "import time\nprint('overloaded_error')\ntime.sleep(0.2)\nraise SystemExit(1)"
    )
    waits: list[float] = []

    started = time.monotonic()
    result = harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[{"markers": ["overloaded_error"], "waits": [0] * 1000}],
        ),
        "go",
        tmp_path / "run",
        timeout=1.0,
        sleep=waits.append,
    )

    assert time.monotonic() - started < 10
    assert "timed out after 1s" in result.report.details
    assert 0 < len(waits) < 1000


def test_an_attempt_is_not_started_once_a_wait_oversleeps_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = script(tmp_path, "print('overloaded_error'); raise SystemExit(1)")
    started: list[list[str]] = []
    real_popen = subprocess.Popen

    def counting_popen(command: list[str], **kwargs: Any) -> Any:
        started.append(command)
        return real_popen(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", counting_popen)

    result = harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[{"markers": ["overloaded_error"], "waits": [0.1, 0.1]}],
        ),
        "go",
        tmp_path / "run",
        timeout=1.0,
        sleep=lambda seconds: time.sleep(1.5),
    )

    assert "timed out after 1s" in result.report.details
    assert len(started) == 1


def test_a_retry_wait_past_the_deadline_is_not_slept(tmp_path: Path) -> None:
    fake = script(tmp_path, "print('overloaded_error'); raise SystemExit(1)")
    waits: list[float] = []

    result = harness.run(
        retrying(
            sys.executable,
            str(fake),
            "{prompt_file}",
            "{outcome_dir}",
            rules=[{"markers": ["overloaded_error"], "waits": [600]}],
        ),
        "go",
        tmp_path / "run",
        timeout=30,
        sleep=waits.append,
    )

    assert "timed out after 30s" in result.report.details
    assert waits == [], "a wait that outlasts the deadline only delays the verdict"


def test_a_probe_is_stopped_at_its_deadline(tmp_path: Path) -> None:
    fake, pid_file = pid_file_script(
        tmp_path, "sys.stdout.write('thinking'); sys.stdout.flush(); time.sleep(30)\n"
    )

    started = time.monotonic()
    result = harness.probe(config(sys.executable, str(fake), "{prompt_file}"), None, timeout=0.5)

    assert time.monotonic() - started < 10
    assert result == harness.ProbeResult(ok=False, detail="timed out after 0.5s")
    assert_reaped(pid_file)


# --- capture scrubs ------------------------------------------------------------


def test_capture_scrubs_credentials_from_text_artifacts(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    token = "ghp_" + "Z" * 36
    (session / "transcript.jsonl").write_text(f'{{"env": "GH_TOKEN={token}"}}\n')
    (session / "blob.bin").write_bytes(token.encode())
    artifacts = tmp_path / "artifacts"

    harness.capture(session, artifacts, "VUL-1")

    copied = (artifacts / "VUL-1" / "transcript.jsonl").read_text()
    assert token not in copied
    assert "<REDACTED:github-token>" in copied
    assert (artifacts / "VUL-1" / "blob.bin").read_bytes() == token.encode(), (
        "binary passes through"
    )


def test_capture_flattens_a_qualified_item_id(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    (session / "t.jsonl").write_text("{}\n")

    harness.capture(session, tmp_path / "artifacts", "acme/api#42")

    assert (tmp_path / "artifacts" / "acme__api#42" / "t.jsonl").is_file()
    assert harness.artifact_name("VUL-1") == "VUL-1"
