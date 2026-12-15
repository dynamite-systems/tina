from __future__ import annotations

import fnmatch
import hashlib
import importlib.metadata
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, runtime_checkable
from urllib.parse import quote

from tina.config import (
    RESERVED_PROXY_ENV_NAMES,
    EgressProxyOptions,
    HarnessConfig,
    SandboxLifecycleMode,
    SandboxOptions,
    _default_env_allowlist,
    _default_env_denylist,
)
from tina.errors import TinaError
from tina.execution import Runner
from tina.executors.base import Executor, ExecutorError
from tina.harness import (
    OUTCOME_PATH_VAR,
    HarnessResult,
    default_timeout,
    outcome_path,
    read_outcome,
    session_path,
    write_prompt,
)
from tina.log import get_logger
from tina.models import SWEEP_ITEM, OutcomeReport, OutcomeStatus

log = get_logger(__name__)

SANDBOX_ID_ENV = "TINA_SANDBOX_ID"

_DRIVER_ENTRY_POINT_GROUP = "tina.sandbox_drivers"
_SANDBOX_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


class SandboxState(StrEnum):
    MISSING = "missing"
    PROVISIONING = "provisioning"
    RUNNING = "running"
    PAUSED = "paused"
    EXPIRED = "expired"
    FAILED = "failed"
    DESTROYED = "destroyed"


class BuiltInSandboxDriver(StrEnum):
    LOCAL = "local"
    MEMORY = "memory"


class SandboxError(ExecutorError):
    pass


class SandboxNotFoundError(SandboxError):
    pass


class SandboxStateError(SandboxError):
    pass


class SandboxLeaseError(SandboxError):
    pass


class SandboxTimeoutError(SandboxError):
    pass


type OutputCallback = Callable[[str], None]
type TokenMinter = Callable[[Sequence[str], str, str, str | None, str], str]
type SandboxDriverFactory = Callable[[SandboxOptions], SandboxDriver]


def _freeze_mapping(values: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType(dict(values))


@dataclass(frozen=True)
class EgressProxyEnv:
    endpoint: str
    ca_bundle: str | None = None
    no_proxy: tuple[str, ...] = ()
    token_env: str = "EGRESS_PROXY_TOKEN"

    def __post_init__(self) -> None:
        object.__setattr__(self, "no_proxy", tuple(self.no_proxy))


@dataclass(frozen=True)
class CheckpointRef:
    name: str
    checkpoint_id: str
    source_sandbox_id: str | None = None
    created_at: datetime | None = None
    metadata: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))


@dataclass(frozen=True)
class SandboxSpec:
    track: str
    item_id: str | None = None
    lifecycle: SandboxLifecycleMode = SandboxLifecycleMode.FORK_PER_TASK
    ttl_seconds: int | None = None
    idle_pause_seconds: int | None = None
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    egress_proxy: EgressProxyEnv | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _freeze_mapping(self.labels))


@dataclass(frozen=True)
class ExecSpec:
    command: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    cwd: str | None = None
    timeout_seconds: float | None = None
    stdin: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "command", tuple(self.command))
        object.__setattr__(self, "env", _freeze_mapping(self.env))

    def __repr__(self) -> str:
        stdin_repr = "<redacted>" if self.stdin is not None else "None"
        return (
            f"ExecSpec(command={self.command!r}, env=<redacted {len(self.env)} vars>, "
            f"cwd={self.cwd!r}, timeout_seconds={self.timeout_seconds!r}, stdin={stdin_repr})"
        )


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class SandboxInfo:
    sandbox_id: str
    state: SandboxState
    generation: int = 1
    track: str | None = None
    item_id: str | None = None
    checkpoint_ref: str | None = None
    leased: bool = False
    run_url: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    expires_at: datetime | None = None
    metadata: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))


@runtime_checkable
class SandboxDriver(Protocol):
    def fork(
        self,
        checkpoint_ref: str | None,
        sandbox_id: str,
        spec: SandboxSpec,
    ) -> SandboxInfo: ...

    def exec(
        self,
        sandbox_id: str,
        spec: ExecSpec,
        *,
        on_output: OutputCallback | None = None,
    ) -> ExecResult: ...

    def pause(self, sandbox_id: str) -> SandboxInfo: ...

    def resume(self, sandbox_id: str) -> SandboxInfo: ...

    def checkpoint(self, sandbox_id: str, name: str) -> CheckpointRef: ...

    def destroy(self, sandbox_id: str, *, expected_generation: int | None = None) -> None: ...

    def status(self, sandbox_id: str) -> SandboxInfo: ...

    def list_sandboxes(self, track: str | None = None) -> list[SandboxInfo]: ...


@runtime_checkable
class AsyncSandboxDriver(SandboxDriver, Protocol):
    def launch(self, sandbox_id: str, spec: ExecSpec) -> None: ...


@runtime_checkable
class StatefulExecutor(Executor, Protocol):
    def provision(
        self,
        sandbox_id: str,
        spec: SandboxSpec,
        *,
        checkpoint_ref: str | None = None,
    ) -> SandboxInfo: ...

    def fork(
        self,
        checkpoint_ref: str | None,
        sandbox_id: str,
        spec: SandboxSpec,
    ) -> SandboxInfo: ...

    def exec(
        self,
        sandbox_id: str,
        spec: ExecSpec,
        *,
        on_output: OutputCallback | None = None,
    ) -> ExecResult: ...

    def pause(self, sandbox_id: str) -> SandboxInfo: ...

    def resume(self, sandbox_id: str) -> SandboxInfo: ...

    def checkpoint(self, sandbox_id: str, name: str) -> CheckpointRef: ...

    def destroy(self, sandbox_id: str, *, expected_generation: int | None = None) -> None: ...

    def status(self, sandbox_id: str) -> SandboxInfo: ...

    def sandbox_id(self, track: str, item_id: str | None = None) -> str: ...


def sandbox_id_for(
    track: str,
    item_id: str | None = None,
    *,
    ephemeral: bool = False,
) -> str:
    track_slug = _slug(track, limit=16) or "track"
    item_slug = _slug(item_id or SWEEP_ITEM, limit=18) or SWEEP_ITEM
    digest = hashlib.sha256(json.dumps([track, item_id]).encode("utf-8")).hexdigest()[:12]
    if ephemeral:
        nonce = secrets.token_hex(4)
        base = f"tina-{track_slug[:12]}-{item_slug[:14]}-{digest}-{nonce}"
    else:
        base = f"tina-{track_slug}-{item_slug}-{digest}"
    return base[:63].rstrip("-")


def _slug(value: str, *, limit: int) -> str:
    cleaned = _SLUG_STRIP.sub("-", value.lower()).strip("-")
    return cleaned[:limit].rstrip("-")


def mint_egress_token(
    command: Sequence[str],
    var: str,
    track: str,
    item_id: str | None,
    sandbox_id: str,
    *,
    timeout: float = 60.0,
) -> str:
    cmd = list(command)
    env = dict(os.environ)
    env["TINA_TOKEN_TRACK"] = track
    env["TINA_TOKEN_ITEM"] = item_id or SWEEP_ITEM
    env["TINA_TOKEN_SANDBOX_ID"] = sandbox_id
    try:
        completed = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxError(
            f"egress proxy token hook for {var} could not run {shlex.join(cmd)}: {exc}",
            fix="Check that token_command is installed on the host and exits within timeout.",
        ) from exc
    token = completed.stdout.strip()
    if completed.returncode != 0 or not token:
        detail = completed.stderr.strip()[:300] or f"exit {completed.returncode}, no output"
        raise SandboxError(f"egress proxy token hook for {var} failed: {detail}")
    if any(ch in token for ch in ("\r", "\n", "\x00")):
        raise SandboxError(f"egress proxy token hook for {var} returned control characters")
    log.info("egress proxy token minted", extra={"var": var, "sandbox_id": sandbox_id})
    return token


def _matches_any(key: str, patterns: Sequence[str]) -> bool:
    upper = key.upper()
    return any(fnmatch.fnmatchcase(upper, pattern.upper()) for pattern in patterns)


def _egress_proxy_env(proxy: EgressProxyOptions | None) -> EgressProxyEnv | None:
    if proxy is None:
        return None
    return EgressProxyEnv(
        endpoint=proxy.endpoint,
        ca_bundle=proxy.ca_bundle,
        no_proxy=tuple(proxy.no_proxy),
        token_env=proxy.token_env,
    )


def build_sandbox_env(
    options: SandboxOptions,
    *,
    host_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    track: str = "",
    item_id: str | None = None,
    sandbox_id: str = "",
    token_minter: TokenMinter | None = None,
) -> dict[str, str]:
    source_env: Mapping[str, str] = os.environ if host_env is None else host_env
    proxy = options.egress_proxy
    allowlist = (
        {name.upper() for name in proxy.env_allowlist}
        if proxy is not None
        else {name.upper() for name in _default_env_allowlist()}
    )
    denylist = (
        [*proxy.env_denylist, "TINA_CONTROL*"]
        if proxy is not None
        else [*_default_env_denylist(), "TINA_CONTROL*"]
    )

    reserved_upper: set[str] = {SANDBOX_ID_ENV.upper()}
    if proxy is not None:
        reserved_upper = reserved_upper.union(RESERVED_PROXY_ENV_NAMES, {proxy.token_env.upper()})

    isolated: dict[str, str] = {}
    for key, value in source_env.items():
        upper = key.upper()
        if upper not in allowlist:
            continue
        if _matches_any(key, denylist):
            continue
        if upper in reserved_upper:
            continue
        isolated[key] = value

    for key, value in (extra_env or {}).items():
        upper = key.upper()
        if _matches_any(key, denylist):
            continue
        if upper in reserved_upper:
            continue
        isolated[key] = value

    if proxy is not None:
        isolated["HTTP_PROXY"] = proxy.endpoint
        isolated["http_proxy"] = proxy.endpoint
        isolated["HTTPS_PROXY"] = proxy.endpoint
        isolated["https_proxy"] = proxy.endpoint
        isolated["ALL_PROXY"] = proxy.endpoint
        isolated["all_proxy"] = proxy.endpoint
        no_proxy_value = ",".join(proxy.no_proxy)
        isolated["NO_PROXY"] = no_proxy_value
        isolated["no_proxy"] = no_proxy_value
        if proxy.ca_bundle is not None:
            isolated["SSL_CERT_FILE"] = proxy.ca_bundle
            isolated["REQUESTS_CA_BUNDLE"] = proxy.ca_bundle
            isolated["NODE_EXTRA_CA_CERTS"] = proxy.ca_bundle
            isolated["CURL_CA_BUNDLE"] = proxy.ca_bundle
            isolated["GIT_SSL_CAINFO"] = proxy.ca_bundle
        if proxy.token_command is not None:
            minter = mint_egress_token if token_minter is None else token_minter
            token = minter(proxy.token_command, proxy.token_env, track, item_id, sandbox_id)
            if not token or any(ch in token for ch in ("\r", "\n", "\x00")):
                raise SandboxError(f"egress proxy token for {proxy.token_env} is invalid")
            isolated[proxy.token_env] = token

    if sandbox_id:
        isolated[SANDBOX_ID_ENV] = sandbox_id
    return isolated


@dataclass
class _Snapshot:
    lock: threading.Lock = field(default_factory=threading.Lock)
    items: list[SandboxInfo] | None = None
    error: ExecutorError | None = None


class SandboxExecutor:
    name = "sandbox"

    def __init__(
        self,
        options: SandboxOptions,
        config_path: Path | str = "tina.toml",
        *,
        driver: SandboxDriver | None = None,
        driver_factories: Mapping[str, SandboxDriverFactory] | None = None,
        env: Mapping[str, str] | None = None,
        token_minter: TokenMinter | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.options = options
        self.config_path = Path(config_path)
        self._driver = driver
        self._driver_factories = dict(driver_factories or {})
        self.env = dict(env or {})
        self._token_minter = token_minter
        self._now = now
        self._driver_lock = threading.Lock()
        self._snapshot_lock = threading.Lock()
        self._snapshot: _Snapshot | None = None

    @property
    def driver(self) -> SandboxDriver:
        return self.resolve_driver()

    def resolve_driver(self) -> SandboxDriver:
        with self._driver_lock:
            if self._driver is not None:
                return self._driver
            self._driver = _build_driver(self.options, self.config_path, self._driver_factories)
            return self._driver

    def sandbox_id(self, track: str, item_id: str | None = None) -> str:
        return sandbox_id_for(
            track,
            item_id,
            ephemeral=self.options.lifecycle is SandboxLifecycleMode.EPHEMERAL,
        )

    def provision(
        self,
        sandbox_id: str,
        spec: SandboxSpec,
        *,
        checkpoint_ref: str | None = None,
    ) -> SandboxInfo:
        return self.fork(checkpoint_ref, sandbox_id, spec)

    def fork(
        self,
        checkpoint_ref: str | None,
        sandbox_id: str,
        spec: SandboxSpec,
    ) -> SandboxInfo:
        return self.driver.fork(checkpoint_ref, sandbox_id, spec)

    def exec(
        self,
        sandbox_id: str,
        spec: ExecSpec,
        *,
        on_output: OutputCallback | None = None,
    ) -> ExecResult:
        return self.driver.exec(sandbox_id, spec, on_output=on_output)

    def pause(self, sandbox_id: str) -> SandboxInfo:
        return self.driver.pause(sandbox_id)

    def resume(self, sandbox_id: str) -> SandboxInfo:
        return self.driver.resume(sandbox_id)

    def checkpoint(self, sandbox_id: str, name: str) -> CheckpointRef:
        return self.driver.checkpoint(sandbox_id, name)

    def destroy(self, sandbox_id: str, *, expected_generation: int | None = None) -> None:
        self.driver.destroy(sandbox_id, expected_generation=expected_generation)

    def status(self, sandbox_id: str) -> SandboxInfo:
        return self.driver.status(sandbox_id)

    def run_url(self) -> str | None:
        sid = os.environ.get(SANDBOX_ID_ENV)
        if not sid or self.options.run_url_template is None:
            return None
        if not _SANDBOX_ID_PATTERN.fullmatch(sid):
            return None
        return self.options.run_url_template.replace("{sandbox_id}", quote(sid, safe=""))

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        current = _Snapshot()
        with self._snapshot_lock:
            self._snapshot = current
        try:
            yield
        finally:
            with self._snapshot_lock:
                if self._snapshot is current:
                    self._snapshot = None

    def running(self, track: str) -> list[str]:
        sandboxes = self._list_for_running(track)
        current = self._now()
        active: list[str] = []
        for info in sandboxes:
            if info.track != track:
                continue
            if info.state not in (SandboxState.PROVISIONING, SandboxState.RUNNING):
                continue
            if not info.leased and info.expires_at is not None and info.expires_at <= current:
                continue
            active.append(info.item_id or SWEEP_ITEM)
        return active

    def _list_for_running(self, track: str) -> list[SandboxInfo]:
        with self._snapshot_lock:
            snap = self._snapshot
        if snap is None:
            return self.driver.list_sandboxes(track=track)
        with snap.lock:
            if snap.error is not None:
                raise snap.error
            if snap.items is None:
                try:
                    snap.items = self.driver.list_sandboxes()
                except ExecutorError as exc:
                    snap.error = exc
                    raise
            return snap.items

    def _build_spec(self, track: str, item_id: str | None) -> SandboxSpec:
        labels = {"track": track, "item": item_id or SWEEP_ITEM}
        return SandboxSpec(
            track=track,
            item_id=item_id,
            lifecycle=self.options.lifecycle,
            ttl_seconds=self.options.ttl_seconds,
            idle_pause_seconds=self.options.idle_pause_seconds,
            labels=labels,
            egress_proxy=_egress_proxy_env(self.options.egress_proxy),
        )

    def _acquire(self, sid: str, track: str, item_id: str | None) -> SandboxInfo:
        spec = self._build_spec(track, item_id)
        checkpoint_ref = self.options.checkpoint_for(track)
        match self.options.lifecycle:
            case SandboxLifecycleMode.EPHEMERAL:
                return self.driver.fork(checkpoint_ref, sid, spec)
            case SandboxLifecycleMode.FORK_PER_TASK | SandboxLifecycleMode.PERSISTENT:
                info = self.driver.status(sid)
                match info.state:
                    case SandboxState.RUNNING | SandboxState.PROVISIONING:
                        raise SandboxLeaseError(
                            f"sandbox {sid!r} is already active ({info.state})",
                            fix="Wait for the active worker turn to finish or destroy the sandbox.",
                        )
                    case SandboxState.PAUSED:
                        try:
                            return self.driver.resume(sid)
                        except (SandboxNotFoundError, SandboxStateError):
                            log.warning(
                                "paused sandbox unavailable; falling back to fresh fork",
                                extra={
                                    "sandbox_id": sid,
                                    "track": track,
                                    "item": item_id or SWEEP_ITEM,
                                },
                            )
                            return self.driver.fork(checkpoint_ref, sid, spec)
                    case (
                        SandboxState.MISSING
                        | SandboxState.DESTROYED
                        | SandboxState.EXPIRED
                        | SandboxState.FAILED
                    ):
                        return self.driver.fork(checkpoint_ref, sid, spec)

    def _safe_destroy(self, sid: str, *, expected_generation: int | None) -> None:
        try:
            self.driver.destroy(sid, expected_generation=expected_generation)
        except Exception as exc:
            log.warning(
                "sandbox cleanup failed",
                extra={"sandbox_id": sid, "error": f"{type(exc).__name__}: {exc}"},
            )

    def _worker_command(self, track: str, item_id: str | None) -> tuple[str, ...]:
        prefix = (
            list(self.options.worker_command)
            if self.options.worker_command is not None
            else [sys.executable, "-m", "tina"]
        )
        command = [*prefix, "run", "--track", track]
        if item_id is not None:
            command += ["--item", item_id]
        config_arg = self.options.worker_config_path or str(self.config_path)
        command += ["--config", config_arg]
        return tuple(command)

    def run_turn(
        self,
        track: str,
        item_id: str | None,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout_seconds: float | None = None,
        stdin: str | None = None,
        on_output: OutputCallback | None = None,
        destroy_on_nonzero: bool = False,
    ) -> ExecResult:
        sid = self.sandbox_id(track, item_id)
        merged_extra = self.env | dict(env or {})
        isolated_env = build_sandbox_env(
            self.options,
            extra_env=merged_extra,
            track=track,
            item_id=item_id,
            sandbox_id=sid,
            token_minter=self._token_minter,
        )
        timeout = self.options.timeout_for(track) if timeout_seconds is None else timeout_seconds
        exec_spec = ExecSpec(
            command=tuple(command),
            env=isolated_env,
            cwd=cwd,
            timeout_seconds=timeout,
            stdin=stdin,
        )
        acquired = self._acquire(sid, track, item_id)
        try:
            result = self.driver.exec(sid, exec_spec, on_output=on_output)
        except BaseException:
            self._safe_destroy(sid, expected_generation=acquired.generation)
            raise

        if result.timed_out:
            self._safe_destroy(sid, expected_generation=acquired.generation)
            raise SandboxTimeoutError(
                f"sandbox {sid!r} timed out executing turn for track {track!r}",
                fix="Increase timeout_seconds or inspect the worker task.",
            )

        match self.options.lifecycle:
            case SandboxLifecycleMode.EPHEMERAL:
                self._safe_destroy(sid, expected_generation=acquired.generation)
            case SandboxLifecycleMode.FORK_PER_TASK | SandboxLifecycleMode.PERSISTENT:
                if destroy_on_nonzero and result.exit_code != 0:
                    self._safe_destroy(sid, expected_generation=acquired.generation)
                else:
                    try:
                        self.driver.pause(sid)
                    except SandboxStateError as exc:
                        if self.driver.status(sid).state is SandboxState.EXPIRED:
                            log.warning(
                                "sandbox expired during turn; destroying after completion",
                                extra={"sandbox_id": sid, "track": track},
                            )
                            self._safe_destroy(sid, expected_generation=acquired.generation)
                        else:
                            self._safe_destroy(sid, expected_generation=acquired.generation)
                            raise SandboxStateError(
                                f"sandbox {sid!r} could not pause after turn: {exc}",
                                fix="Check the sandbox driver health; the sandbox was destroyed.",
                            ) from exc
                    except Exception as exc:
                        self._safe_destroy(sid, expected_generation=acquired.generation)
                        raise SandboxStateError(
                            f"sandbox {sid!r} could not pause after turn: {exc}",
                            fix="Check the sandbox driver health; the sandbox was destroyed.",
                        ) from exc
        return result

    def enqueue(self, track: str, item_id: str | None = None) -> None:
        command = self._worker_command(track, item_id)
        driver = self.driver
        if isinstance(driver, AsyncSandboxDriver):
            sid = self.sandbox_id(track, item_id)
            isolated_env = build_sandbox_env(
                self.options,
                extra_env=self.env,
                track=track,
                item_id=item_id,
                sandbox_id=sid,
                token_minter=self._token_minter,
            )
            exec_spec = ExecSpec(
                command=command,
                env=isolated_env,
                timeout_seconds=self.options.timeout_for(track),
            )
            acquired = self._acquire(sid, track, item_id)
            try:
                driver.launch(sid, exec_spec)
            except BaseException:
                self._safe_destroy(sid, expected_generation=acquired.generation)
                raise
            log.info(
                "sandbox worker launched",
                extra={"track": track, "item": item_id or "", "sandbox_id": sid},
            )
            return

        result = self.run_turn(track, item_id, command, destroy_on_nonzero=True)
        if result.exit_code != 0:
            worker = (
                f"sweep worker for track {track}"
                if item_id is None
                else f"worker for track {track} item {item_id}"
            )
            output_tail = (result.stderr.strip() or result.stdout.strip())[-500:]
            cause = (
                output_tail
                or "`tina run` exits nonzero only when Tina or the worker itself failed;"
                " an agent reporting `failed` exits 0"
            )
            raise ExecutorError(
                f"sandbox {worker} exited with code {result.exit_code}",
                cause=cause,
                fix="Inspect the worker output, fix the failure, and dispatch again.",
            )

    def make_runner(self, track: str, item_id: str | None = None) -> Runner:
        def _run(
            harness_config: HarnessConfig,
            prompt_text: str,
            workdir: Path,
            /,
            *,
            model: str | None,
            env: dict[str, str] | None,
        ) -> HarnessResult:
            prompt_file = write_prompt(prompt_text, workdir)
            session_dir = (
                session_path(workdir) if harness_config.command.uses("session_dir") else None
            )
            if session_dir is not None:
                session_dir.mkdir(parents=True, exist_ok=True)
            command = harness_config.command.render(
                prompt_file, workdir, model=model, session_dir=session_dir
            )
            turn_env = dict(env or {}) | {OUTCOME_PATH_VAR: str(outcome_path(workdir))}
            timeout = self.options.timeout_for(track) or default_timeout()
            try:
                result = self.run_turn(
                    track,
                    item_id,
                    command,
                    env=turn_env,
                    timeout_seconds=timeout,
                )
            except SandboxTimeoutError:
                return HarnessResult(
                    report=OutcomeReport(
                        outcome=OutcomeStatus.FAILED,
                        details=f"agent timed out after {timeout:g}s",
                    ),
                    exit_code=None,
                    session_dir=session_dir,
                )
            report = read_outcome(outcome_path(workdir), result.exit_code)
            return HarnessResult(
                report=report,
                exit_code=result.exit_code,
                session_dir=session_dir,
            )

        return _run


def _validate_driver_instance(name: str, instance: object) -> SandboxDriver:
    if not isinstance(instance, SandboxDriver):
        raise ExecutorError(
            f"sandbox driver {name!r} returned {type(instance).__name__}, expected SandboxDriver",
            fix="Ensure the driver factory returns an object implementing SandboxDriver.",
        )
    return instance


def _load_entry_point_driver(options: SandboxOptions) -> SandboxDriver | None:
    eps = importlib.metadata.entry_points(group=_DRIVER_ENTRY_POINT_GROUP)
    for ep in eps:
        if ep.name != options.driver:
            continue
        try:
            loaded = ep.load()
            return _validate_driver_instance(options.driver, loaded(options))
        except TinaError:
            raise
        except Exception as exc:
            raise ExecutorError(
                f"sandbox driver {options.driver!r} failed to load: {exc}",
                fix="Check the installed driver package and driver_options.",
            ) from exc
    return None


def _build_driver(
    options: SandboxOptions,
    config_path: Path,
    factories: Mapping[str, SandboxDriverFactory],
) -> SandboxDriver:
    if options.driver in factories:
        try:
            return _validate_driver_instance(options.driver, factories[options.driver](options))
        except TinaError:
            raise
        except Exception as exc:
            raise ExecutorError(
                f"sandbox driver {options.driver!r} failed to initialize: {exc}",
                fix="Check [executors.sandbox].driver_options and driver dependencies.",
            ) from exc

    from tina.executors.sandbox_drivers import InMemorySandboxDriver, LocalSandboxDriver

    match options.driver:
        case BuiltInSandboxDriver.MEMORY:
            return InMemorySandboxDriver()
        case BuiltInSandboxDriver.LOCAL:
            raw_dir = options.driver_options.get("state_dir")
            if raw_dir is not None:
                if not isinstance(raw_dir, str) or not raw_dir.strip():
                    raise ExecutorError(
                        "[executors.sandbox].driver_options.state_dir must be a non-empty string",
                        fix="Set state_dir to a valid directory path or omit it.",
                    )
                root = Path(raw_dir)
                if not root.is_absolute():
                    root = config_path.parent / root
            else:
                root = config_path.parent / ".tina-sandboxes"
            return LocalSandboxDriver(root_dir=root)
        case _:
            resolved = _load_entry_point_driver(options)
            if resolved is not None:
                return resolved
            known = ", ".join(sorted({*(d.value for d in BuiltInSandboxDriver), *factories}))
            raise ExecutorError(
                f"unknown sandbox driver {options.driver!r}",
                fix=(
                    f"Set [executors.sandbox].driver to one of: {known}, "
                    "or register an entry point."
                ),
            )
