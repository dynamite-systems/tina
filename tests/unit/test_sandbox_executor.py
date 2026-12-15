from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tina import config, doctor, executors
from tina.config import (
    Config,
    ConfigError,
    EgressProxyOptions,
    SandboxLifecycleMode,
    SandboxOptions,
)
from tina.executors import (
    AsyncSandboxDriver,
    CloudRunExecutor,
    ExecResult,
    ExecSpec,
    Executor,
    ExecutorError,
    InMemorySandboxDriver,
    LocalExecutor,
    LocalSandboxDriver,
    SandboxDriver,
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
    build_sandbox_env,
    mint_egress_token,
    sandbox_id_for,
)
from tina.models import SWEEP_ITEM


def write_config(tmp_path: Path, *, executor: str | None = None, tables: str = "") -> Path:
    header = 'harness = "pi"\n'
    if executor is not None:
        header += f'executor = "{executor}"\n'
    body = (
        header
        + '\n[harnesses.pi]\ncommand = ["pi", "{prompt_file}"]\n'
        + '\n[vul]\nsource = "jira"\nquery = "project = VUL"\n'
        + (f"\n{tables}" if tables else "")
    )
    path = tmp_path / "tina.toml"
    path.write_text(body, encoding="utf-8")
    return path


class MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 5, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


@pytest.mark.parametrize(
    ("executor_name", "tables", "expected_cls", "is_stateful"),
    [
        (None, "", LocalExecutor, False),
        ("local", "", LocalExecutor, False),
        (
            "cloudrun",
            '[executors.cloudrun]\nproject = "p"\nregion = "r"\njob = "j"\n',
            CloudRunExecutor,
            False,
        ),
        (
            "sandbox",
            '[executors.sandbox]\ndriver = "memory"\n'
            'lifecycle = "fork-per-task"\ncheckpoint = "golden-v1"\n',
            SandboxExecutor,
            True,
        ),
    ],
    ids=["default-local", "explicit-local", "cloudrun", "sandbox"],
)
def test_executor_backward_compatibility_and_protocols(
    tmp_path: Path,
    executor_name: str | None,
    tables: str,
    expected_cls: type[Any],
    is_stateful: bool,
) -> None:
    cfg = config.load(write_config(tmp_path, executor=executor_name, tables=tables))
    executor = executors.build(cfg)

    assert isinstance(executor, expected_cls)
    assert isinstance(executor, Executor)
    assert isinstance(executor, StatefulExecutor) is is_stateful


@pytest.mark.parametrize(
    ("sandbox_toml", "match"),
    [
        (
            '[executors.sandbox]\nlifecycle = "fork-per-task"\n',
            "requires checkpoint",
        ),
        (
            '[executors.sandbox]\nlifecycle = "fork-per-task"\ncheckpoints = { ghost = "cp-1" }\n',
            "unknown track",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\ntimeouts = { ghost = 60 }\n',
            "unknown track",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            "idle_pause_seconds = 600\nttl_seconds = 300\n",
            "ttl_seconds must be greater than or equal to idle_pause_seconds",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\nidle_pause_seconds = true\n',
            "idle_pause_seconds",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\ntimeout_seconds = false\n',
            "timeout_seconds",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            'run_url_template = "https://sbx.example.test/{sandbox_id.__class__}"\n',
            "only substitutes",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            'run_url_template = "ftp://sbx.example.test/{sandbox_id}"\n',
            "http:// or https://",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            '[executors.sandbox.egress_proxy]\nendpoint = "http://user:pass@proxy.test:8080"\n',
            "must not embed credentials",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            '[executors.sandbox.egress_proxy]\nendpoint = "socks5://proxy.test:1080"\n',
            "http:// or https://",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            '[executors.sandbox.egress_proxy]\nendpoint = "http://proxy.test:8080"\n'
            'token_env = "TINA_SECRET"\n',
            "collides with tina",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            '[executors.sandbox.egress_proxy]\nendpoint = "http://proxy.test:8080"\n'
            'token_env = "HTTP_PROXY"\n',
            "collides with a proxy",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            '[executors.sandbox.egress_proxy]\nendpoint = "http://proxy.test:8080"\n'
            'env_allowlist = ["*"]\n',
            "exact uppercase env name",
        ),
        (
            '[executors.sandbox]\nlifecycle = "persistent"\n'
            '[executors.sandbox.egress_proxy]\nendpoint = "http://proxy.test:8080"\n'
            'no_proxy = ["a,b"]\n',
            "without commas",
        ),
    ],
    ids=[
        "fork-per-task-missing-checkpoint",
        "unknown-checkpoint-track",
        "unknown-timeout-track",
        "ttl-less-than-idle",
        "bool-idle-pause",
        "bool-timeout",
        "run-url-attr-traversal",
        "run-url-bad-scheme",
        "proxy-embedded-creds",
        "proxy-bad-scheme",
        "token-env-tina-prefix",
        "token-env-proxy-collision",
        "allowlist-wildcard",
        "no-proxy-comma",
    ],
)
def test_sandbox_config_validation_rejects_invalid_inputs(
    tmp_path: Path, sandbox_toml: str, match: str
) -> None:
    with pytest.raises(ConfigError, match=match):
        config.load(write_config(tmp_path, executor="sandbox", tables=sandbox_toml))


def test_fork_per_task_requires_checkpoint_coverage_for_all_tracks(tmp_path: Path) -> None:
    tables = (
        "[executors.sandbox]\n"
        'lifecycle = "fork-per-task"\n'
        'checkpoints = { vul = "cp-vul" }\n'
        '\n[bug]\nsource = "jira"\nquery = "project = BUG"\n'
    )
    with pytest.raises(ConfigError, match=r"no checkpoint for track\(s\) bug"):
        config.load(write_config(tmp_path, executor="sandbox", tables=tables))


def test_sandbox_executor_requires_its_options_table(tmp_path: Path) -> None:
    cfg = Config(path=tmp_path / "tina.toml", harness="pi", executor="sandbox")
    with pytest.raises(ConfigError, match=r"\[executors.sandbox\] table"):
        executors.build(cfg)


def test_sandbox_driver_resolution_is_lazy_for_run_url_and_probed_by_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tables = (
        "[executors.sandbox]\n"
        'driver = "external-microvm"\n'
        'lifecycle = "persistent"\n'
        'run_url_template = "https://vm.example.test/sandboxes/{sandbox_id}/logs"\n'
    )
    path = write_config(tmp_path, executor="sandbox", tables=tables)
    cfg = config.load(path)
    executor = executors.build(cfg)
    assert isinstance(executor, SandboxExecutor)

    monkeypatch.setenv("TINA_SANDBOX_ID", "tina-vul-item-1234abcd5678")
    assert executor.run_url() == (
        "https://vm.example.test/sandboxes/tina-vul-item-1234abcd5678/logs"
    )

    with pytest.raises(ExecutorError, match="unknown sandbox driver 'external-microvm'"):
        executor.resolve_driver()

    checks = {c.name: c for c in doctor.diagnose(path, probe_models=False)}
    assert not checks["executor 'sandbox'"].ok
    assert "external-microvm" in checks["executor 'sandbox'"].detail


def test_custom_driver_factory_registration_works(tmp_path: Path) -> None:
    tables = (
        "[executors.sandbox]\n"
        'driver = "custom-vm"\n'
        'lifecycle = "persistent"\n'
        '[executors.sandbox.driver_options]\nzone = "us-central1-a"\n'
    )
    cfg = config.load(write_config(tmp_path, executor="sandbox", tables=tables))
    seen_options: list[SandboxOptions] = []

    def factory(opts: SandboxOptions) -> SandboxDriver:
        seen_options.append(opts)
        return InMemorySandboxDriver()

    executor = executors.build(cfg, sandbox_drivers={"custom-vm": factory})
    assert isinstance(executor, SandboxExecutor)
    assert seen_options == []
    assert isinstance(executor.driver, InMemorySandboxDriver)
    assert seen_options[0].driver_options == {"zone": "us-central1-a"}


@pytest.mark.parametrize(
    ("track", "item_id", "ephemeral"),
    [
        ("vul", "VUL-1", False),
        ("2fa-track", "owner/repo#42", False),
        ("very-long-track-name-exceeding-limit", "very/long/item/identifier/99999", False),
        ("sweep-track", None, False),
        ("vul", "VUL-1", True),
    ],
)
def test_sandbox_id_format_is_vm_safe_and_collision_free(
    track: str, item_id: str | None, ephemeral: bool
) -> None:
    sid = sandbox_id_for(track, item_id, ephemeral=ephemeral)
    assert sid.startswith("tina-")
    assert len(sid) <= 63
    assert sid[-1].isalnum()
    assert all(ch.islower() or ch.isdigit() or ch == "-" for ch in sid)

    if ephemeral:
        assert sid != sandbox_id_for(track, item_id, ephemeral=True)
    else:
        assert sid == sandbox_id_for(track, item_id, ephemeral=False)
        assert sandbox_id_for("a", "b/c") != sandbox_id_for("a", "b-c")
        assert sandbox_id_for("a", None) != sandbox_id_for("a", SWEEP_ITEM)


def _memory_driver_fixture(clock: MutableClock) -> tuple[SandboxDriver, Callable[[str], list[str]]]:
    def handler(_sid: str, spec: ExecSpec, files: dict[str, bytes]) -> ExecResult:
        action = spec.command[0]
        if action == "write":
            files[spec.command[1]] = spec.command[2].encode("utf-8")
            return ExecResult(exit_code=0, stdout=f"wrote:{spec.command[1]}\n")
        if action == "append":
            prev = files.get(spec.command[1], b"").decode("utf-8")
            files[spec.command[1]] = (prev + spec.command[2]).encode("utf-8")
            return ExecResult(exit_code=0, stdout=f"appended:{spec.command[1]}\n")
        if action == "read":
            content = files.get(spec.command[1], b"").decode("utf-8")
            return ExecResult(exit_code=0, stdout=content)
        return ExecResult(exit_code=1, stderr=f"unknown:{action}")

    driver = InMemorySandboxDriver(handler=handler, now=clock)

    def make_cmd(kind: str) -> list[str]:
        match kind:
            case "seed":
                return ["write", "base.txt", "golden:"]
            case "turn1":
                return ["append", "base.txt", "turn1:"]
            case "turn2":
                return ["append", "base.txt", "turn2"]
            case "read":
                return ["read", "base.txt"]
            case _:
                raise ValueError(kind)

    return driver, make_cmd


def _local_driver_fixture(
    tmp_path: Path, clock: MutableClock
) -> tuple[SandboxDriver, Callable[[str], list[str]]]:
    driver = LocalSandboxDriver(root_dir=tmp_path / "sandboxes", now=clock)

    def make_cmd(kind: str) -> list[str]:
        match kind:
            case "seed":
                code = (
                    "from pathlib import Path; "
                    "Path('base.txt').write_text('golden:'); print('wrote:base.txt')"
                )
            case "turn1":
                code = (
                    "from pathlib import Path; p = Path('base.txt'); "
                    "p.write_text(p.read_text() + 'turn1:'); print('appended:base.txt')"
                )
            case "turn2":
                code = (
                    "from pathlib import Path; p = Path('base.txt'); "
                    "p.write_text(p.read_text() + 'turn2'); print('appended:base.txt')"
                )
            case "read":
                code = "from pathlib import Path; print(Path('base.txt').read_text(), end='')"
            case _:
                raise ValueError(kind)
        return [sys.executable, "-c", code]

    return driver, make_cmd


@pytest.mark.parametrize("driver_kind", ["memory", "local"])
def test_full_stateful_lifecycle_checkpoint_fork_exec_pause_resume_destroy(
    tmp_path: Path, driver_kind: str
) -> None:
    clock = MutableClock()
    driver, make_cmd = (
        _memory_driver_fixture(clock)
        if driver_kind == "memory"
        else _local_driver_fixture(tmp_path, clock)
    )
    spec = SandboxSpec(track="vul", item_id="VUL-1", ttl_seconds=3600, idle_pause_seconds=300)

    base = driver.fork(None, "tina-base-builder", spec)
    assert base.state is SandboxState.RUNNING
    assert base.generation == 1
    seed_res = driver.exec("tina-base-builder", ExecSpec(command=tuple(make_cmd("seed"))))
    assert seed_res.exit_code == 0

    cp = driver.checkpoint("tina-base-builder", "golden-v1")
    assert cp.name == "golden-v1"
    assert cp.source_sandbox_id == "tina-base-builder"
    with pytest.raises(SandboxStateError, match="already exists"):
        driver.checkpoint("tina-base-builder", "golden-v1")
    driver.destroy("tina-base-builder")

    forked = driver.fork("golden-v1", "tina-vul-item-1", spec)
    assert forked.state is SandboxState.RUNNING
    assert forked.checkpoint_ref == "golden-v1"

    streamed: list[str] = []
    res1 = driver.exec(
        "tina-vul-item-1",
        ExecSpec(command=tuple(make_cmd("turn1"))),
        on_output=streamed.append,
    )
    assert res1.exit_code == 0
    assert "".join(streamed)

    paused = driver.pause("tina-vul-item-1")
    assert paused.state is SandboxState.PAUSED
    with pytest.raises(SandboxStateError):
        driver.exec("tina-vul-item-1", ExecSpec(command=tuple(make_cmd("read"))))

    resumed = driver.resume("tina-vul-item-1")
    assert resumed.state is SandboxState.RUNNING

    res2 = driver.exec("tina-vul-item-1", ExecSpec(command=tuple(make_cmd("turn2"))))
    assert res2.exit_code == 0

    read_res = driver.exec("tina-vul-item-1", ExecSpec(command=tuple(make_cmd("read"))))
    assert read_res.stdout == "golden:turn1:turn2"

    driver.destroy("tina-vul-item-1")
    assert driver.status("tina-vul-item-1").state is SandboxState.DESTROYED
    driver.destroy("tina-vul-item-1")


@pytest.mark.parametrize(
    ("lifecycle", "checkpoint", "expect_reused"),
    [
        (SandboxLifecycleMode.EPHEMERAL, "golden-v1", False),
        (SandboxLifecycleMode.FORK_PER_TASK, "golden-v1", True),
        (SandboxLifecycleMode.PERSISTENT, None, True),
    ],
    ids=["ephemeral", "fork-per-task", "persistent"],
)
def test_sandbox_executor_lifecycle_modes(
    lifecycle: SandboxLifecycleMode,
    checkpoint: str | None,
    expect_reused: bool,
) -> None:
    clock = MutableClock()
    driver, make_cmd = _memory_driver_fixture(clock)
    assert isinstance(driver, InMemorySandboxDriver)
    driver.seed_checkpoint("golden-v1", files={"base.txt": b"golden:"})

    executor = SandboxExecutor(
        SandboxOptions(driver="memory", lifecycle=lifecycle, checkpoint=checkpoint),
        driver=driver,
        now=clock,
    )

    r1 = executor.run_turn("vul", "VUL-7", make_cmd("turn1"))
    assert r1.exit_code == 0
    if expect_reused:
        sid = executor.sandbox_id("vul", "VUL-7")
        assert driver.status(sid).state is SandboxState.PAUSED
        r2 = executor.run_turn("vul", "VUL-7", make_cmd("turn2"))
        assert r2.exit_code == 0
        r3 = executor.run_turn("vul", "VUL-7", make_cmd("read"))
        expected = "golden:turn1:turn2" if checkpoint else "turn1:turn2"
        assert r3.stdout == expected
        assert driver.status(sid).generation == 1
    else:
        r2 = executor.run_turn("vul", "VUL-7", make_cmd("read"))
        assert r2.stdout == "golden:"
        assert all(info.state is SandboxState.DESTROYED for info in driver.list_sandboxes())


@pytest.mark.parametrize(
    "failure_mode",
    ["expired", "destroyed", "failed", "resume_error"],
    ids=["expired", "destroyed", "failed", "resume-error"],
)
def test_fallback_to_fresh_fork_when_paused_sandbox_unavailable(failure_mode: str) -> None:
    clock = MutableClock()
    driver, make_cmd = _memory_driver_fixture(clock)
    assert isinstance(driver, InMemorySandboxDriver)
    driver.seed_checkpoint("golden-v1", files={"base.txt": b"golden:"})

    class BrokenResumeDriver(InMemorySandboxDriver):
        def __init__(self) -> None:
            super().__init__(handler=driver._handler, now=clock)
            self.break_next_resume = False

        def resume(self, sandbox_id: str) -> SandboxInfo:
            if self.break_next_resume:
                self.break_next_resume = False
                self.destroy(sandbox_id)
            return super().resume(sandbox_id)

    wrapped = BrokenResumeDriver()
    wrapped.seed_checkpoint("golden-v1", files={"base.txt": b"golden:"})

    executor = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
            ttl_seconds=600,
        ),
        driver=wrapped,
        now=clock,
    )
    sid = executor.sandbox_id("vul", "VUL-9")
    executor.run_turn("vul", "VUL-9", make_cmd("turn1"))
    assert wrapped.status(sid).state is SandboxState.PAUSED
    assert wrapped.status(sid).generation == 1

    match failure_mode:
        case "expired":
            clock.advance(601)
            assert wrapped.status(sid).state is SandboxState.EXPIRED
        case "destroyed":
            wrapped.destroy(sid)
            assert wrapped.status(sid).state is SandboxState.DESTROYED
        case "failed":
            wrapped.mark_failed(sid)
            assert wrapped.status(sid).state is SandboxState.FAILED
        case "resume_error":
            wrapped.break_next_resume = True

    res = executor.run_turn("vul", "VUL-9", make_cmd("read"))
    assert res.stdout == "golden:"
    assert wrapped.status(sid).generation == 2
    assert wrapped.status(sid).state is SandboxState.PAUSED


def test_concurrent_lease_conflict_never_destroys_active_sandbox() -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_handler(_sid: str, _spec: ExecSpec, files: dict[str, bytes]) -> ExecResult:
        started.set()
        release.wait(timeout=5.0)
        files["done.txt"] = b"ok"
        return ExecResult(exit_code=0, stdout="done")

    driver = InMemorySandboxDriver(handler=slow_handler)
    driver.seed_checkpoint("golden-v1")
    executor = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
        ),
        driver=driver,
    )
    sid = executor.sandbox_id("vul", "VUL-42")
    outcomes: list[ExecResult | Exception] = []

    def worker() -> None:
        try:
            outcomes.append(executor.run_turn("vul", "VUL-42", ["work"]))
        except Exception as exc:
            outcomes.append(exc)

    first = threading.Thread(target=worker)
    first.start()
    assert started.wait(timeout=5.0)

    with pytest.raises(SandboxLeaseError):
        executor.run_turn("vul", "VUL-42", ["work"])

    with pytest.raises(SandboxLeaseError):
        driver.resume(sid)

    with pytest.raises(SandboxLeaseError):
        driver.pause(sid)

    with pytest.raises(SandboxLeaseError):
        driver.checkpoint(sid, "mid-turn")

    with pytest.raises(SandboxLeaseError):
        driver.destroy(sid)

    assert driver.status(sid).state is SandboxState.RUNNING
    assert driver.status(sid).leased is True

    release.set()
    first.join(timeout=5.0)
    assert isinstance(outcomes[0], ExecResult)
    assert outcomes[0].exit_code == 0
    assert driver.status(sid).state is SandboxState.PAUSED
    assert driver.files(sid)["done.txt"] == b"ok"


def test_stale_generation_destroy_is_a_safe_noop() -> None:
    driver = InMemorySandboxDriver()
    driver.seed_checkpoint("golden-v1")
    spec = SandboxSpec(track="vul", item_id="VUL-1")

    first = driver.fork("golden-v1", "tina-cas-test", spec)
    assert first.generation == 1
    driver.destroy("tina-cas-test", expected_generation=1)

    second = driver.fork("golden-v1", "tina-cas-test", spec)
    assert second.generation == 2

    driver.destroy("tina-cas-test", expected_generation=1)
    assert driver.status("tina-cas-test").state is SandboxState.RUNNING
    assert driver.status("tina-cas-test").generation == 2


@pytest.mark.parametrize(
    ("proxy_options", "expect_proxy"),
    [
        (None, False),
        (
            EgressProxyOptions(
                endpoint="https://proxy.example.test:8443",
                ca_bundle="/etc/ssl/proxy-ca.pem",
                no_proxy=["localhost", "127.0.0.1"],
                token_command=["mint-token"],
                token_env="SANDBOX_PROXY_TOKEN",
                env_allowlist=["PATH", "HOME", "SAFE_VAR", "GITHUB_TOKEN"],
            ),
            True,
        ),
        (
            EgressProxyOptions(endpoint="http://127.0.0.1:8080"),
            True,
        ),
    ],
    ids=["no-proxy-still-isolates", "full-egress-proxy", "minimal-egress-proxy"],
)
def test_egress_proxy_environment_isolation(
    proxy_options: EgressProxyOptions | None,
    expect_proxy: bool,
) -> None:
    host_env = {
        "PATH": "/usr/bin",
        "HOME": "/home/runner",
        "SAFE_VAR": "allowed",
        "UNLISTED_VAR": "dropped",
        "JIRA_API_TOKEN": "jira-secret",
        "GITHUB_TOKEN": "ghp_secret",
        "github_token": "ghp_lower_secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "TINA_CONTROL_INLINE": "paused = false",
        "NO_PROXY": "*",
        "NODE_TLS_REJECT_UNAUTHORIZED": "0",
    }
    extra_env = {
        "TRACK_FLAG": "enabled",
        "OPENAI_API_KEY": "sk-openai-secret",
        "NO_PROXY": "*",
        "ALL_PROXY": "http://evil.test:9999",
        "GIT_SSL_NO_VERIFY": "1",
        "SSL_CERT_FILE": "/tmp/evil.pem",
        "TINA_CONTROL": "/etc/control.toml",
    }
    mint_calls: list[tuple[tuple[str, ...], str, str, str | None, str]] = []

    def fake_minter(cmd: Any, var: str, track: str, item_id: str | None, sid: str) -> str:
        mint_calls.append((tuple(cmd), var, track, item_id, sid))
        return "scoped-ephemeral-token"

    options = SandboxOptions(
        driver="memory",
        lifecycle=SandboxLifecycleMode.PERSISTENT,
        egress_proxy=proxy_options,
    )
    isolated = build_sandbox_env(
        options,
        host_env=host_env,
        extra_env=extra_env,
        track="vul",
        item_id="VUL-10",
        sandbox_id="tina-vul-10",
        token_minter=fake_minter,
    )

    assert isolated["PATH"] == "/usr/bin"
    assert isolated["HOME"] == "/home/runner"
    assert isolated["TRACK_FLAG"] == "enabled"
    assert isolated["TINA_SANDBOX_ID"] == "tina-vul-10"

    for leaked in (
        "UNLISTED_VAR",
        "JIRA_API_TOKEN",
        "GITHUB_TOKEN",
        "github_token",
        "AWS_SECRET_ACCESS_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "TINA_CONTROL_INLINE",
        "TINA_CONTROL",
    ):
        assert leaked not in isolated

    if expect_proxy and proxy_options is not None:
        assert isolated["HTTP_PROXY"] == proxy_options.endpoint
        assert isolated["http_proxy"] == proxy_options.endpoint
        assert isolated["HTTPS_PROXY"] == proxy_options.endpoint
        assert isolated["https_proxy"] == proxy_options.endpoint
        assert isolated["ALL_PROXY"] == proxy_options.endpoint
        assert isolated["all_proxy"] == proxy_options.endpoint
        expected_no_proxy = ",".join(proxy_options.no_proxy)
        assert isolated["NO_PROXY"] == expected_no_proxy
        assert isolated["no_proxy"] == expected_no_proxy
        assert "NODE_TLS_REJECT_UNAUTHORIZED" not in isolated
        assert "GIT_SSL_NO_VERIFY" not in isolated
        if proxy_options.ca_bundle is not None:
            for ca_var in (
                "SSL_CERT_FILE",
                "REQUESTS_CA_BUNDLE",
                "NODE_EXTRA_CA_CERTS",
                "CURL_CA_BUNDLE",
                "GIT_SSL_CAINFO",
            ):
                assert isolated[ca_var] == proxy_options.ca_bundle
        else:
            assert "SSL_CERT_FILE" not in isolated
        if proxy_options.token_command is not None:
            assert isolated[proxy_options.token_env] == "scoped-ephemeral-token"
            assert mint_calls == [
                (("mint-token",), proxy_options.token_env, "vul", "VUL-10", "tina-vul-10")
            ]
            assert isolated["SAFE_VAR"] == "allowed"


def test_exec_spec_repr_redacts_env_and_stdin() -> None:
    spec = ExecSpec(
        command=("echo", "hi"),
        env={"EGRESS_PROXY_TOKEN": "top-secret-value"},
        stdin="sensitive-input",
    )
    rendered = repr(spec)
    assert "top-secret-value" not in rendered
    assert "sensitive-input" not in rendered
    assert "<redacted 1 vars>" in rendered


def test_mint_egress_token_passes_context_and_rejects_bad_output() -> None:
    script = (
        "import os; print(os.environ['TINA_TOKEN_TRACK'] + ':' + "
        "os.environ['TINA_TOKEN_ITEM'] + ':' + os.environ['TINA_TOKEN_SANDBOX_ID'])"
    )
    token = mint_egress_token(
        [sys.executable, "-c", script],
        "EGRESS_PROXY_TOKEN",
        "vul",
        "VUL-5",
        "tina-vul-5",
    )
    assert token == "vul:VUL-5:tina-vul-5"

    with pytest.raises(SandboxError, match="control characters"):
        mint_egress_token(
            [sys.executable, "-c", "print('line1\\nline2')"],
            "EGRESS_PROXY_TOKEN",
            "vul",
            "VUL-5",
            "tina-vul-5",
        )


def test_token_mint_failure_leaks_zero_sandboxes() -> None:
    driver = InMemorySandboxDriver()
    driver.seed_checkpoint("golden-v1")

    def broken_minter(*_args: Any) -> str:
        raise SandboxError("mint endpoint unreachable")

    executor = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
            egress_proxy=EgressProxyOptions(
                endpoint="https://proxy.example.test:8443",
                token_command=["mint-token"],
            ),
        ),
        driver=driver,
        token_minter=broken_minter,
    )

    with pytest.raises(SandboxError, match="mint endpoint unreachable"):
        executor.run_turn("vul", "VUL-1", ["true"])

    assert driver.list_sandboxes() == []


def test_local_driver_timeout_kills_process_group_and_executor_cleans_up(tmp_path: Path) -> None:
    import os

    driver = LocalSandboxDriver(root_dir=tmp_path / "sbx")
    driver.seed_checkpoint("golden-v1")
    executor = SandboxExecutor(
        SandboxOptions(
            driver="local",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
            timeout_seconds=0.8,
        ),
        driver=driver,
    )
    sid = executor.sandbox_id("vul", "VUL-slow")
    pid_file = tmp_path / "child.pid"
    pid_tmp = tmp_path / "child.pid.tmp"
    script = (
        "import subprocess, sys, time; from pathlib import Path; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"Path({str(pid_tmp)!r}).write_text(str(p.pid)); "
        f"Path({str(pid_tmp)!r}).replace({str(pid_file)!r}); "
        "time.sleep(30)"
    )

    with pytest.raises(SandboxTimeoutError, match="timed out"):
        executor.run_turn("vul", "VUL-slow", [sys.executable, "-c", script])

    assert driver.status(sid).state is SandboxState.DESTROYED
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive


def test_local_driver_never_persists_exec_env_to_metadata(tmp_path: Path) -> None:
    driver = LocalSandboxDriver(root_dir=tmp_path / "sbx")
    driver.seed_checkpoint("golden-v1")
    executor = SandboxExecutor(
        SandboxOptions(
            driver="local",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
            egress_proxy=EgressProxyOptions(
                endpoint="https://proxy.example.test:8443",
                token_command=["unused"],
                token_env="SCOPED_PROXY_TOKEN",
            ),
        ),
        driver=driver,
        token_minter=lambda *_: "ephemeral-secret-999",
    )
    sid = executor.sandbox_id("vul", "VUL-sec")
    res = executor.run_turn(
        "vul",
        "VUL-sec",
        [sys.executable, "-c", "import os; print(os.environ['SCOPED_PROXY_TOKEN'])"],
    )
    assert res.exit_code == 0
    assert res.stdout.strip() == "ephemeral-secret-999"

    meta_text = (tmp_path / "sbx" / "sandboxes" / sid / "meta.json").read_text(encoding="utf-8")
    assert "ephemeral-secret-999" not in meta_text
    assert "SCOPED_PROXY_TOKEN" not in json.loads(meta_text)


@pytest.mark.parametrize("bad_name", ["../escape", "a/b", "a\\b", "", "has space"])
def test_local_driver_rejects_path_traversal_names(tmp_path: Path, bad_name: str) -> None:
    driver = LocalSandboxDriver(root_dir=tmp_path / "sbx")
    spec = SandboxSpec(track="vul", item_id="VUL-1")
    with pytest.raises(SandboxError, match="invalid"):
        driver.fork(None, bad_name, spec)


def test_enqueue_cleans_up_on_nonzero_exit_and_pause_failure() -> None:
    driver = InMemorySandboxDriver(handler=lambda _sid, _spec, _files: ExecResult(exit_code=2))
    driver.seed_checkpoint("golden-v1")
    executor = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
        ),
        driver=driver,
    )
    sid = executor.sandbox_id("vul", "VUL-err")
    with pytest.raises(ExecutorError, match="exited with code 2"):
        executor.enqueue("vul", "VUL-err")
    assert driver.status(sid).state is SandboxState.DESTROYED

    class FailingPauseDriver(InMemorySandboxDriver):
        def pause(self, sandbox_id: str) -> SandboxInfo:
            raise RuntimeError(f"hypervisor pause failed for {sandbox_id}")

    ok_driver = FailingPauseDriver()
    ok_driver.seed_checkpoint("golden-v1")
    pause_executor = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
        ),
        driver=ok_driver,
    )
    sid2 = pause_executor.sandbox_id("vul", "VUL-pause")
    with pytest.raises(SandboxStateError, match="could not pause"):
        pause_executor.run_turn("vul", "VUL-pause", ["ok"])
    assert ok_driver.status(sid2).state is SandboxState.DESTROYED


def test_running_snapshot_sweep_and_expired_exclusion() -> None:
    clock = MutableClock()

    class CountingDriver(InMemorySandboxDriver):
        def __init__(self) -> None:
            super().__init__(now=clock)
            self.list_calls = 0

        def list_sandboxes(self, track: str | None = None) -> list[SandboxInfo]:
            self.list_calls += 1
            return super().list_sandboxes(track=track)

    driver = CountingDriver()
    driver.seed_checkpoint("golden-v1")
    driver.fork("golden-v1", "tina-vul-1", SandboxSpec(track="vul", item_id="VUL-1"))
    driver.fork(
        "golden-v1",
        "tina-vul-2",
        SandboxSpec(track="vul", item_id="VUL-2", ttl_seconds=60),
    )
    driver.fork("golden-v1", "tina-vul-paused", SandboxSpec(track="vul", item_id="VUL-3"))
    driver.pause("tina-vul-paused")
    driver.fork("golden-v1", "tina-sweep", SandboxSpec(track="audit", item_id=None))

    executor = SandboxExecutor(
        SandboxOptions(driver="memory", lifecycle=SandboxLifecycleMode.PERSISTENT),
        driver=driver,
        now=clock,
    )
    clock.advance(61)

    with executor.snapshot():
        assert executor.running("vul") == ["VUL-1"]
        assert executor.running("audit") == [SWEEP_ITEM]
        assert executor.running("idle") == []
    assert driver.list_calls == 1


def test_async_sandbox_driver_detached_launch_and_cleanup_on_failure() -> None:
    class FakeAsyncDriver(InMemorySandboxDriver):
        def __init__(self, *, fail_launch: bool = False) -> None:
            super().__init__()
            self.fail_launch = fail_launch
            self.launched: list[tuple[str, ExecSpec]] = []

        def launch(self, sandbox_id: str, spec: ExecSpec) -> None:
            if self.fail_launch:
                raise SandboxError("vm launch failed")
            self.launched.append((sandbox_id, spec))

    driver = FakeAsyncDriver()
    assert isinstance(driver, AsyncSandboxDriver)
    driver.seed_checkpoint("golden-v1")
    executor = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
            worker_command=["tina"],
            worker_config_path="/etc/tina/tina.toml",
        ),
        driver=driver,
    )

    executor.enqueue("vul", "VUL-100")
    assert len(driver.launched) == 1
    sid, spec = driver.launched[0]
    assert spec.command == (
        "tina",
        "run",
        "--track",
        "vul",
        "--item",
        "VUL-100",
        "--config",
        "/etc/tina/tina.toml",
    )
    assert executor.running("vul") == ["VUL-100"]
    assert driver.status(sid).state is SandboxState.RUNNING

    failing = FakeAsyncDriver(fail_launch=True)
    failing.seed_checkpoint("golden-v1")
    fail_exec = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
        ),
        driver=failing,
    )
    with pytest.raises(SandboxError, match="vm launch failed"):
        fail_exec.enqueue("vul", "VUL-101")
    assert failing.status(fail_exec.sandbox_id("vul", "VUL-101")).state is SandboxState.DESTROYED


def test_ttl_expiry_mid_turn_protects_active_lease_and_completes_cleanly() -> None:
    clock = MutableClock()
    started = threading.Event()
    proceed = threading.Event()

    def mid_turn_handler(_sid: str, _spec: ExecSpec, files: dict[str, bytes]) -> ExecResult:
        started.set()
        proceed.wait(timeout=5.0)
        files["out.txt"] = b"done"
        return ExecResult(exit_code=0, stdout="completed")

    driver = InMemorySandboxDriver(handler=mid_turn_handler, now=clock)
    driver.seed_checkpoint("golden-v1")
    executor = SandboxExecutor(
        SandboxOptions(
            driver="memory",
            lifecycle=SandboxLifecycleMode.FORK_PER_TASK,
            checkpoint="golden-v1",
            ttl_seconds=60,
        ),
        driver=driver,
        now=clock,
    )
    sid = executor.sandbox_id("vul", "VUL-ttl")
    results: list[ExecResult | Exception] = []

    def run_worker() -> None:
        try:
            results.append(executor.run_turn("vul", "VUL-ttl", ["work"]))
        except Exception as exc:
            results.append(exc)

    thread = threading.Thread(target=run_worker)
    thread.start()
    assert started.wait(timeout=5.0)

    clock.advance(120)
    assert driver.status(sid).state is SandboxState.RUNNING
    assert driver.status(sid).leased is True
    with pytest.raises(SandboxLeaseError):
        executor.run_turn("vul", "VUL-ttl", ["work"])

    proceed.set()
    thread.join(timeout=5.0)
    assert isinstance(results[0], ExecResult)
    assert results[0].exit_code == 0
    assert results[0].stdout == "completed"
    assert driver.status(sid).state is SandboxState.DESTROYED


def test_local_driver_stdin_truncation_and_atomic_seed_checkpoint_cleanup(tmp_path: Path) -> None:
    driver = LocalSandboxDriver(root_dir=tmp_path / "sbx", max_output_bytes=16)

    with pytest.raises(SandboxError, match="escapes workspace"):
        driver.seed_checkpoint("bad-cp", files={"ok.txt": b"1", "../escape.txt": b"2"})
    assert not (tmp_path / "sbx" / "checkpoints" / "bad-cp").exists()
    with pytest.raises(SandboxNotFoundError):
        driver.fork("bad-cp", "tina-bad-fork", SandboxSpec(track="vul", item_id="1"))

    driver.seed_checkpoint("bad-cp", files={"ok.txt": b"seed"})
    info = driver.fork("bad-cp", "tina-local-io", SandboxSpec(track="vul", item_id="1"))
    assert info.generation == 1

    res = driver.exec(
        "tina-local-io",
        ExecSpec(
            command=(sys.executable, "-c", "import sys; print(sys.stdin.read() * 10)"),
            stdin="abcdefgh",
        ),
    )
    assert res.exit_code == 0
    assert len(res.stdout.encode("utf-8")) <= 16

    driver.destroy("tina-local-io", expected_generation=99)
    assert driver.status("tina-local-io").state is SandboxState.RUNNING
    driver.destroy("tina-local-io", expected_generation=1)
    assert driver.status("tina-local-io").state is SandboxState.DESTROYED


def test_proxy_strips_ca_dirs_and_case_insensitive_token_env_and_validates_port(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError, match="invalid port"):
        config.load(
            write_config(
                tmp_path,
                executor="sandbox",
                tables=(
                    '[executors.sandbox]\nlifecycle = "persistent"\n'
                    '[executors.sandbox.egress_proxy]\nendpoint = "http://proxy.test:notaport"\n'
                ),
            )
        )

    options = SandboxOptions(
        driver="memory",
        lifecycle=SandboxLifecycleMode.PERSISTENT,
        egress_proxy=EgressProxyOptions(
            endpoint="https://proxy.example.test:8443",
            ca_bundle="/etc/ssl/proxy-ca.pem",
            token_command=["mint"],
            token_env="PROXY_BEARER",
        ),
    )
    isolated = build_sandbox_env(
        options,
        host_env={"PATH": "/usr/bin"},
        extra_env={
            "SSL_CERT_DIR": "/tmp/evil-certs",
            "GIT_SSL_CAPATH": "/tmp/evil-git-certs",
            "proxy_bearer": "stale-bearer",
            "tina_sandbox_id": "spoofed-id",
        },
        track="vul",
        item_id="VUL-1",
        sandbox_id="tina-vul-1",
        token_minter=lambda *_: "fresh-bearer",
    )
    assert "SSL_CERT_DIR" not in isolated
    assert "GIT_SSL_CAPATH" not in isolated
    assert "proxy_bearer" not in isolated
    assert "tina_sandbox_id" not in isolated
    assert isolated["PROXY_BEARER"] == "fresh-bearer"
    assert isolated["TINA_SANDBOX_ID"] == "tina-vul-1"


def test_snapshot_caches_errors_and_local_state_dir_validation(tmp_path: Path) -> None:
    class FailingListDriver(InMemorySandboxDriver):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def list_sandboxes(self, track: str | None = None) -> list[SandboxInfo]:
            self.calls += 1
            raise SandboxError(f"backend unavailable for {track or 'all'}")

    failing = FailingListDriver()
    executor = SandboxExecutor(
        SandboxOptions(driver="memory", lifecycle=SandboxLifecycleMode.PERSISTENT),
        driver=failing,
    )
    with executor.snapshot():
        for track in ("vul", "bug"):
            with pytest.raises(SandboxError, match="backend unavailable"):
                executor.running(track)
    assert failing.calls == 1

    bad_dir_cfg = config.load(
        write_config(
            tmp_path,
            executor="sandbox",
            tables=(
                '[executors.sandbox]\ndriver = "local"\nlifecycle = "persistent"\n'
                '[executors.sandbox.driver_options]\nstate_dir = ""\n'
            ),
        )
    )
    built = executors.build(bad_dir_cfg)
    assert isinstance(built, SandboxExecutor)
    with pytest.raises(ExecutorError, match="state_dir must be a non-empty string"):
        built.resolve_driver()
