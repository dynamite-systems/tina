from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tina import cli, config
from tina.config import SandboxLifecycleMode, SandboxOptions
from tina.executors import (
    ExecResult,
    ExecSpec,
    InMemorySandboxDriver,
    LocalSandboxDriver,
    SandboxExecutor,
    SandboxState,
)
from tina.models import OutcomeReport, OutcomeStatus, WorkItem
from tina.sources.base import ClaimPrognosis


class FakeSource:
    def __init__(self, items: list[WorkItem]) -> None:
        self.items = items
        self.claims: list[str] = []

    def query(self, q: str) -> list[WorkItem]:
        return list(self.items) if q else []

    def matches(self, item_id: str, q: str) -> bool:
        return bool(item_id and q)

    def get(self, item_id: str) -> WorkItem:
        return next(item for item in self.items if item.id == item_id)

    def claim(self, item: WorkItem) -> bool:
        self.claims.append(item.id)
        return True

    def claim_prognosis(self, item: WorkItem) -> ClaimPrognosis:
        return ClaimPrognosis(would_claim=bool(item.id))

    def claimed(self, q: str) -> list[WorkItem]:
        return [] if q else []

    def annotate(self, item: WorkItem, comment: str) -> None:
        if item.id and comment:
            return None
        return None

    def block(self, item: WorkItem) -> None:
        if item.id:
            return None
        return None

    def login(self) -> str:
        return "bot"


def _write_project(tmp_path: Path, agent_script: Path) -> Path:
    skill_dir = tmp_path / "tracks" / "remediate"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: remediate\ndescription: Fix issues.\n---\nWork item: $WORK_ITEM_KEY\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "tina.toml"
    cfg_path.write_text(
        f'harness = "fake"\n'
        f'executor = "sandbox"\n'
        f'tracks_dir = "tracks"\n'
        f"\n"
        f"[harnesses.fake]\n"
        f'command = ["{sys.executable}", "{agent_script}", "{{prompt_file}}", "{{outcome_dir}}"]\n'
        f"\n"
        f"[executors.sandbox]\n"
        f'driver = "local"\n'
        f'lifecycle = "fork-per-task"\n'
        f'checkpoint = "golden-v1"\n'
        f'run_url_template = "https://sandboxes.example.test/{{sandbox_id}}"\n'
        f"\n"
        f"[vul]\n"
        f'source = "jira"\n'
        f'query = "project = VUL"\n'
        f'track = "remediate"\n',
        encoding="utf-8",
    )
    return cfg_path


def test_dispatch_track_resumes_paused_sandbox_across_follow_up_turns(tmp_path: Path) -> None:
    turns: list[tuple[str, int]] = []

    def handler(sid: str, _spec: ExecSpec, files: dict[str, bytes]) -> ExecResult:
        count = int(files.get("turns", b"0").decode("utf-8")) + 1
        files["turns"] = str(count).encode("utf-8")
        turns.append((sid, count))
        return ExecResult(exit_code=0)

    driver = InMemorySandboxDriver(handler=handler)
    driver.seed_checkpoint("golden-v1", files={"turns": b"0"})

    agent = tmp_path / "noop.py"
    agent.write_text("pass\n", encoding="utf-8")
    cfg = config.load(_write_project(tmp_path, agent))
    executor = SandboxExecutor(
        cfg.sandbox_options(),
        cfg.path,
        driver=driver,
    )
    source = FakeSource([WorkItem(id="VUL-77", source="jira", title="Bump dep")])

    cli.dispatch_track(cfg, "vul", limit=1, source=source, executor=executor)
    sid = executor.sandbox_id("vul", "VUL-77")
    assert driver.status(sid).state is SandboxState.PAUSED
    assert driver.status(sid).generation == 1

    cli.dispatch_track(cfg, "vul", limit=1, source=source, executor=executor)
    assert driver.status(sid).state is SandboxState.PAUSED
    assert driver.status(sid).generation == 1
    assert turns == [(sid, 1), (sid, 2)]


def test_run_item_with_sandbox_make_runner_executes_and_resumes_across_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json, pathlib, sys\n"
        "marker = pathlib.Path('workspace_state.txt')\n"
        "prev = marker.read_text()\n"
        "turn = prev.count('turn:') + 1\n"
        "marker.write_text(f'{prev}turn:{turn};')\n"
        "outcome = {'outcome': 'resolved', 'details': marker.read_text()}\n"
        "pathlib.Path(sys.argv[2], 'outcome.json').write_text(json.dumps(outcome))\n",
        encoding="utf-8",
    )
    cfg = config.load(_write_project(tmp_path, agent))
    driver = LocalSandboxDriver(root_dir=tmp_path / "sbx-root")
    driver.seed_checkpoint("golden-v1", files={"workspace_state.txt": b"seed;"})

    options = SandboxOptions(
        driver="local",
        lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
        checkpoint="golden-v1",
        run_url_template="https://sandboxes.example.test/{sandbox_id}",
    )
    executor = SandboxExecutor(
        options,
        cfg.path,
        driver=driver,
    )
    sid = executor.sandbox_id("vul", "VUL-88")
    monkeypatch.setenv("TINA_SANDBOX_ID", sid)
    source = FakeSource([WorkItem(id="VUL-88", source="jira", title="Fix issue")])

    def passthrough_verify(report: OutcomeReport) -> OutcomeReport:
        return report

    first = cli.run_item(
        cfg,
        "vul",
        "VUL-88",
        source=source,
        executor=executor,
        runner=executor.make_runner("vul", "VUL-88"),
        verifier=passthrough_verify,
    )
    assert first is not None
    assert first.effective_status is OutcomeStatus.RESOLVED
    assert first.report.details == "seed;turn:1;"
    assert first.run_url == f"https://sandboxes.example.test/{sid}"
    assert driver.status(sid).state is SandboxState.PAUSED
    assert driver.status(sid).generation == 1

    second = cli.run_item(
        cfg,
        "vul",
        "VUL-88",
        source=source,
        executor=executor,
        runner=executor.make_runner("vul", "VUL-88"),
        verifier=passthrough_verify,
    )
    assert second is not None
    assert second.report.details == "seed;turn:1;turn:2;"
    assert driver.status(sid).state is SandboxState.PAUSED
    assert driver.status(sid).generation == 1


def test_dispatch_tracks_with_sandbox_executor_uses_snapshot_once(tmp_path: Path) -> None:
    agent = tmp_path / "noop.py"
    agent.write_text("pass\n", encoding="utf-8")
    cfg_path = _write_project(tmp_path, agent)
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + '\n[bug]\nsource = "jira"\nquery = "project = BUG"\ntrack = "remediate"\n',
        encoding="utf-8",
    )
    cfg = config.load(cfg_path)

    class CountingDriver(InMemorySandboxDriver):
        def __init__(self) -> None:
            super().__init__()
            self.list_calls = 0

        def list_sandboxes(self, track: str | None = None):
            self.list_calls += 1
            return super().list_sandboxes(track=track)

    driver = CountingDriver()
    driver.seed_checkpoint("golden-v1")
    executor = SandboxExecutor(cfg.sandbox_options(), cfg.path, driver=driver)
    failed = cli.dispatch_tracks(
        cfg,
        ["vul", "bug"],
        limit=1,
        sources={
            "vul": FakeSource([WorkItem(id="VUL-1", source="jira")]),
            "bug": FakeSource([WorkItem(id="BUG-1", source="jira")]),
        },
        executor=executor,
    )
    assert failed == []
    assert driver.list_calls == 1
    assert driver.status(executor.sandbox_id("vul", "VUL-1")).state is SandboxState.PAUSED
    assert driver.status(executor.sandbox_id("bug", "BUG-1")).state is SandboxState.PAUSED
