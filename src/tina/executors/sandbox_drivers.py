from __future__ import annotations

import codecs
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from tina.executors.sandbox import (
    CheckpointRef,
    ExecResult,
    ExecSpec,
    OutputCallback,
    SandboxError,
    SandboxInfo,
    SandboxLeaseError,
    SandboxNotFoundError,
    SandboxSpec,
    SandboxState,
    SandboxStateError,
)

type MemoryExecHandler = Callable[[str, ExecSpec, dict[str, bytes]], ExecResult]

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DEFAULT_MAX_OUTPUT_BYTES = 1_048_576


def _validate_name(value: str, *, kind: str) -> None:
    if not _SAFE_NAME.fullmatch(value) or ".." in value:
        raise SandboxError(
            f"invalid {kind} {value!r}",
            fix=f"Use only letters, digits, '.', '_', or '-' for {kind}.",
        )


def _default_memory_handler(
    _sandbox_id: str, _spec: ExecSpec, _files: dict[str, bytes]
) -> ExecResult:
    return ExecResult(exit_code=0)


@dataclass
class _MemoryCheckpoint:
    ref: CheckpointRef
    files: dict[str, bytes]


@dataclass
class _MemorySandbox:
    sandbox_id: str
    state: SandboxState
    generation: int
    track: str | None
    item_id: str | None
    checkpoint_ref: str | None
    leased: bool = False
    run_url: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    expires_at: datetime | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)

    def to_info(self) -> SandboxInfo:
        return SandboxInfo(
            sandbox_id=self.sandbox_id,
            state=self.state,
            generation=self.generation,
            track=self.track,
            item_id=self.item_id,
            checkpoint_ref=self.checkpoint_ref,
            leased=self.leased,
            run_url=self.run_url,
            created_at=self.created_at,
            updated_at=self.updated_at,
            expires_at=self.expires_at,
            metadata=self.metadata,
        )


class InMemorySandboxDriver:
    def __init__(
        self,
        *,
        handler: MemoryExecHandler | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._handler = _default_memory_handler if handler is None else handler
        self._now = now
        self._lock = threading.RLock()
        self._sandboxes: dict[str, _MemorySandbox] = {}
        self._generations: dict[str, int] = {}
        self._checkpoints: dict[str, _MemoryCheckpoint] = {}

    def seed_checkpoint(
        self,
        name: str,
        *,
        files: Mapping[str, bytes] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> CheckpointRef:
        _validate_name(name, kind="checkpoint name")
        with self._lock:
            if name in self._checkpoints:
                raise SandboxStateError(f"checkpoint {name!r} already exists")
            ref = CheckpointRef(
                name=name,
                checkpoint_id=f"cp-{uuid.uuid4().hex[:12]}",
                source_sandbox_id=None,
                created_at=self._now(),
                metadata=metadata or {},
            )
            self._checkpoints[name] = _MemoryCheckpoint(ref=ref, files=dict(files or {}))
            return ref

    def files(self, sandbox_id: str) -> dict[str, bytes]:
        with self._lock:
            record = self._sandboxes.get(sandbox_id)
            if record is None or record.state is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            return dict(record.files)

    def mark_failed(self, sandbox_id: str) -> SandboxInfo:
        with self._lock:
            record = self._sandboxes.get(sandbox_id)
            if record is None or record.state is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            record.state = SandboxState.FAILED
            record.leased = False
            record.updated_at = self._now()
            return record.to_info()

    def _refresh_expiry(self, record: _MemorySandbox) -> None:
        if (
            record.state in (SandboxState.RUNNING, SandboxState.PAUSED)
            and not record.leased
            and record.expires_at is not None
            and self._now() >= record.expires_at
        ):
            record.state = SandboxState.EXPIRED
            record.updated_at = self._now()

    def fork(
        self,
        checkpoint_ref: str | None,
        sandbox_id: str,
        spec: SandboxSpec,
    ) -> SandboxInfo:
        _validate_name(sandbox_id, kind="sandbox_id")
        if checkpoint_ref is not None:
            _validate_name(checkpoint_ref, kind="checkpoint_ref")
        with self._lock:
            existing = self._sandboxes.get(sandbox_id)
            if existing is not None:
                self._refresh_expiry(existing)
                match existing.state:
                    case SandboxState.RUNNING | SandboxState.PROVISIONING | SandboxState.PAUSED:
                        raise SandboxLeaseError(
                            f"sandbox {sandbox_id!r} already exists in state {existing.state}"
                        )
                    case (
                        SandboxState.MISSING
                        | SandboxState.DESTROYED
                        | SandboxState.EXPIRED
                        | SandboxState.FAILED
                    ):
                        pass

            files: dict[str, bytes] = {}
            if checkpoint_ref is not None:
                cp = self._checkpoints.get(checkpoint_ref)
                if cp is None:
                    raise SandboxNotFoundError(f"checkpoint {checkpoint_ref!r} not found")
                files = dict(cp.files)

            now = self._now()
            generation = self._generations.get(sandbox_id, 0) + 1
            self._generations[sandbox_id] = generation
            expires_at = (
                now + timedelta(seconds=spec.ttl_seconds) if spec.ttl_seconds is not None else None
            )
            record = _MemorySandbox(
                sandbox_id=sandbox_id,
                state=SandboxState.RUNNING,
                generation=generation,
                track=spec.track,
                item_id=spec.item_id,
                checkpoint_ref=checkpoint_ref,
                leased=False,
                created_at=now,
                updated_at=now,
                expires_at=expires_at,
                metadata=dict(spec.labels),
                files=files,
            )
            self._sandboxes[sandbox_id] = record
            return record.to_info()

    def exec(
        self,
        sandbox_id: str,
        spec: ExecSpec,
        *,
        on_output: OutputCallback | None = None,
    ) -> ExecResult:
        with self._lock:
            record = self._sandboxes.get(sandbox_id)
            if record is None or record.state is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            self._refresh_expiry(record)
            if record.leased:
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is already running a turn")
            if record.state is not SandboxState.RUNNING:
                raise SandboxStateError(
                    f"sandbox {sandbox_id!r} cannot exec in state {record.state}"
                )
            record.leased = True
            record.updated_at = self._now()
            workspace = record.files

        started = time.monotonic()
        try:
            result = self._handler(sandbox_id, spec, workspace)
        finally:
            with self._lock:
                record.leased = False
                record.updated_at = self._now()

        if on_output is not None:
            if result.stdout:
                on_output(result.stdout)
            if result.stderr:
                on_output(result.stderr)
        if result.duration_seconds == 0.0:
            return ExecResult(
                exit_code=result.exit_code,
                stdout=result.stdout,
                stderr=result.stderr,
                timed_out=result.timed_out,
                duration_seconds=round(time.monotonic() - started, 4),
            )
        return result

    def pause(self, sandbox_id: str) -> SandboxInfo:
        with self._lock:
            record = self._sandboxes.get(sandbox_id)
            if record is None or record.state is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            self._refresh_expiry(record)
            if record.leased:
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is leased and cannot pause")
            if record.state is not SandboxState.RUNNING:
                raise SandboxStateError(
                    f"sandbox {sandbox_id!r} cannot pause from state {record.state}"
                )
            record.state = SandboxState.PAUSED
            record.updated_at = self._now()
            return record.to_info()

    def resume(self, sandbox_id: str) -> SandboxInfo:
        with self._lock:
            record = self._sandboxes.get(sandbox_id)
            if record is None or record.state is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            self._refresh_expiry(record)
            match record.state:
                case SandboxState.RUNNING | SandboxState.PROVISIONING:
                    raise SandboxLeaseError(
                        f"sandbox {sandbox_id!r} is already active ({record.state})"
                    )
                case SandboxState.PAUSED:
                    record.state = SandboxState.RUNNING
                    record.updated_at = self._now()
                    return record.to_info()
                case _:
                    raise SandboxStateError(
                        f"sandbox {sandbox_id!r} cannot resume from state {record.state}"
                    )

    def checkpoint(self, sandbox_id: str, name: str) -> CheckpointRef:
        _validate_name(name, kind="checkpoint name")
        with self._lock:
            if name in self._checkpoints:
                raise SandboxStateError(f"checkpoint {name!r} already exists")
            record = self._sandboxes.get(sandbox_id)
            if record is None or record.state is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            self._refresh_expiry(record)
            if record.leased:
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is leased and cannot checkpoint")
            if record.state not in (SandboxState.RUNNING, SandboxState.PAUSED):
                raise SandboxStateError(
                    f"sandbox {sandbox_id!r} cannot checkpoint from state {record.state}"
                )
            ref = CheckpointRef(
                name=name,
                checkpoint_id=f"cp-{uuid.uuid4().hex[:12]}",
                source_sandbox_id=sandbox_id,
                created_at=self._now(),
                metadata=dict(record.metadata),
            )
            self._checkpoints[name] = _MemoryCheckpoint(ref=ref, files=dict(record.files))
            return ref

    def destroy(self, sandbox_id: str, *, expected_generation: int | None = None) -> None:
        with self._lock:
            record = self._sandboxes.get(sandbox_id)
            if record is None or record.state is SandboxState.DESTROYED:
                return
            if expected_generation is not None and record.generation != expected_generation:
                return
            if record.leased:
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is leased and cannot destroy")
            record.state = SandboxState.DESTROYED
            record.files.clear()
            record.updated_at = self._now()

    def status(self, sandbox_id: str) -> SandboxInfo:
        with self._lock:
            record = self._sandboxes.get(sandbox_id)
            if record is None:
                return SandboxInfo(
                    sandbox_id=sandbox_id,
                    state=SandboxState.MISSING,
                    generation=0,
                )
            self._refresh_expiry(record)
            return record.to_info()

    def list_sandboxes(self, track: str | None = None) -> list[SandboxInfo]:
        with self._lock:
            results: list[SandboxInfo] = []
            for record in self._sandboxes.values():
                self._refresh_expiry(record)
                if track is not None and record.track != track:
                    continue
                results.append(record.to_info())
            return results


def _parse_dt(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    return datetime.fromisoformat(raw)


def _format_dt(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


class LocalSandboxDriver:
    def __init__(
        self,
        root_dir: Path | str,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
    ) -> None:
        self.root_dir = Path(root_dir)
        self._now = now
        self._max_output_bytes = max_output_bytes
        self._thread_lock = threading.RLock()

    @property
    def _sandboxes_dir(self) -> Path:
        return self.root_dir / "sandboxes"

    @property
    def _checkpoints_dir(self) -> Path:
        return self.root_dir / "checkpoints"

    def _sandbox_dir(self, sandbox_id: str) -> Path:
        _validate_name(sandbox_id, kind="sandbox_id")
        return self._sandboxes_dir / sandbox_id

    def _workspace_dir(self, sandbox_id: str) -> Path:
        return self._sandbox_dir(sandbox_id) / "workspace"

    def _meta_path(self, sandbox_id: str) -> Path:
        return self._sandbox_dir(sandbox_id) / "meta.json"

    def _checkpoint_dir(self, name: str) -> Path:
        _validate_name(name, kind="checkpoint name")
        return self._checkpoints_dir / name

    @contextmanager
    def _state_lock(self) -> Iterator[None]:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        lock_file = self.root_dir / ".lock"
        with self._thread_lock, lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read_meta(self, sandbox_id: str) -> dict[str, object] | None:
        path = self._meta_path(sandbox_id)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _write_meta(self, sandbox_id: str, data: dict[str, object]) -> None:
        path = self._meta_path(sandbox_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def _info_from_meta(self, data: dict[str, object]) -> SandboxInfo:
        raw_meta = data.get("metadata")
        metadata = (
            {str(k): str(v) for k, v in raw_meta.items()} if isinstance(raw_meta, dict) else {}
        )
        return SandboxInfo(
            sandbox_id=str(data["sandbox_id"]),
            state=SandboxState(str(data["state"])),
            generation=int(str(data.get("generation", 1))),
            track=None if data.get("track") is None else str(data["track"]),
            item_id=None if data.get("item_id") is None else str(data["item_id"]),
            checkpoint_ref=(
                None if data.get("checkpoint_ref") is None else str(data["checkpoint_ref"])
            ),
            leased=bool(data.get("leased", False)),
            run_url=None if data.get("run_url") is None else str(data["run_url"]),
            created_at=_parse_dt(
                None if data.get("created_at") is None else str(data["created_at"])
            ),
            updated_at=_parse_dt(
                None if data.get("updated_at") is None else str(data["updated_at"])
            ),
            expires_at=_parse_dt(
                None if data.get("expires_at") is None else str(data["expires_at"])
            ),
            metadata=metadata,
        )

    def _refresh_meta(self, sandbox_id: str, data: dict[str, object]) -> dict[str, object]:
        state = SandboxState(str(data["state"]))
        expires = _parse_dt(None if data.get("expires_at") is None else str(data["expires_at"]))
        if (
            state in (SandboxState.RUNNING, SandboxState.PAUSED)
            and not bool(data.get("leased", False))
            and expires is not None
            and self._now() >= expires
        ):
            data["state"] = SandboxState.EXPIRED.value
            data["updated_at"] = _format_dt(self._now())
            self._write_meta(sandbox_id, data)
        return data

    def seed_checkpoint(
        self,
        name: str,
        *,
        files: Mapping[str, bytes] | None = None,
    ) -> CheckpointRef:
        cp_dir = self._checkpoint_dir(name)
        with self._state_lock():
            if cp_dir.exists():
                raise SandboxStateError(f"checkpoint {name!r} already exists")
            self._checkpoints_dir.mkdir(parents=True, exist_ok=True)
            staging = self._checkpoints_dir / f".tmp-{name}-{uuid.uuid4().hex[:8]}"
            try:
                workspace = staging / "workspace"
                workspace.mkdir(parents=True, exist_ok=True)
                for rel, content in (files or {}).items():
                    target = (workspace / rel).resolve()
                    if not target.is_relative_to(workspace.resolve()):
                        raise SandboxError(f"checkpoint file path {rel!r} escapes workspace")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                now = self._now()
                ref = CheckpointRef(
                    name=name,
                    checkpoint_id=f"cp-{uuid.uuid4().hex[:12]}",
                    source_sandbox_id=None,
                    created_at=now,
                )
                (staging / "checkpoint.json").write_text(
                    json.dumps(
                        {
                            "name": ref.name,
                            "checkpoint_id": ref.checkpoint_id,
                            "created_at": _format_dt(now),
                        }
                    ),
                    encoding="utf-8",
                )
                staging.replace(cp_dir)
                return ref
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise

    def workspace_path(self, sandbox_id: str) -> Path:
        return self._workspace_dir(sandbox_id)

    def fork(
        self,
        checkpoint_ref: str | None,
        sandbox_id: str,
        spec: SandboxSpec,
    ) -> SandboxInfo:
        sbx_dir = self._sandbox_dir(sandbox_id)
        ws_dir = self._workspace_dir(sandbox_id)
        with self._state_lock():
            existing = self._read_meta(sandbox_id)
            prev_generation = 0
            if existing is not None:
                existing = self._refresh_meta(sandbox_id, existing)
                prev_generation = int(str(existing.get("generation", 0)))
                state = SandboxState(str(existing["state"]))
                match state:
                    case SandboxState.RUNNING | SandboxState.PROVISIONING | SandboxState.PAUSED:
                        raise SandboxLeaseError(
                            f"sandbox {sandbox_id!r} already exists in state {state}"
                        )
                    case (
                        SandboxState.MISSING
                        | SandboxState.DESTROYED
                        | SandboxState.EXPIRED
                        | SandboxState.FAILED
                    ):
                        pass

            cp_ws: Path | None = None
            if checkpoint_ref is not None:
                cp_root = self._checkpoint_dir(checkpoint_ref)
                cp_ws = cp_root / "workspace"
                if not (cp_root / "checkpoint.json").is_file() or not cp_ws.is_dir():
                    raise SandboxNotFoundError(f"checkpoint {checkpoint_ref!r} not found")

            if ws_dir.exists():
                shutil.rmtree(ws_dir)
            sbx_dir.mkdir(parents=True, exist_ok=True)
            if cp_ws is not None:
                shutil.copytree(cp_ws, ws_dir, symlinks=True)
            else:
                ws_dir.mkdir(parents=True, exist_ok=True)

            now = self._now()
            expires_at = (
                now + timedelta(seconds=spec.ttl_seconds) if spec.ttl_seconds is not None else None
            )
            data: dict[str, object] = {
                "sandbox_id": sandbox_id,
                "state": SandboxState.RUNNING.value,
                "generation": prev_generation + 1,
                "track": spec.track,
                "item_id": spec.item_id,
                "checkpoint_ref": checkpoint_ref,
                "leased": False,
                "run_url": None,
                "created_at": _format_dt(now),
                "updated_at": _format_dt(now),
                "expires_at": _format_dt(expires_at),
                "metadata": dict(spec.labels),
            }
            self._write_meta(sandbox_id, data)
            return self._info_from_meta(data)

    def exec(
        self,
        sandbox_id: str,
        spec: ExecSpec,
        *,
        on_output: OutputCallback | None = None,
    ) -> ExecResult:
        with self._state_lock():
            data = self._read_meta(sandbox_id)
            if data is None or SandboxState(str(data["state"])) is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            data = self._refresh_meta(sandbox_id, data)
            if bool(data.get("leased", False)):
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is already running a turn")
            state = SandboxState(str(data["state"]))
            if state is not SandboxState.RUNNING:
                raise SandboxStateError(f"sandbox {sandbox_id!r} cannot exec in state {state}")
            generation = int(str(data.get("generation", 1)))
            data["leased"] = True
            data["updated_at"] = _format_dt(self._now())
            self._write_meta(sandbox_id, data)
            cwd = Path(spec.cwd) if spec.cwd is not None else self._workspace_dir(sandbox_id)

        started = time.monotonic()
        try:
            return self._run_subprocess(spec, cwd, on_output, started)
        finally:
            with self._state_lock():
                current = self._read_meta(sandbox_id)
                if current is not None and int(str(current.get("generation", 0))) == generation:
                    current["leased"] = False
                    current["updated_at"] = _format_dt(self._now())
                    self._write_meta(sandbox_id, current)

    def _run_subprocess(
        self,
        spec: ExecSpec,
        cwd: Path,
        on_output: OutputCallback | None,
        started: float,
    ) -> ExecResult:
        try:
            proc = subprocess.Popen(
                list(spec.command),
                cwd=cwd,
                env=dict(spec.env),
                stdin=subprocess.PIPE if spec.stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise SandboxError(f"local sandbox could not start command: {exc}") from exc

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        assert proc.stdout is not None
        assert proc.stderr is not None
        out_fd = os.dup(proc.stdout.fileno())
        err_fd = os.dup(proc.stderr.fileno())
        out_reader = threading.Thread(
            target=_drain_stream,
            args=(out_fd, stdout_chunks, self._max_output_bytes, on_output),
            daemon=True,
        )
        err_reader = threading.Thread(
            target=_drain_stream,
            args=(err_fd, stderr_chunks, self._max_output_bytes, on_output),
            daemon=True,
        )
        out_reader.start()
        err_reader.start()

        stdin_writer: threading.Thread | None = None
        if spec.stdin is not None and proc.stdin is not None:
            stdin_writer = threading.Thread(
                target=_feed_stdin,
                args=(proc.stdin, spec.stdin.encode("utf-8")),
                daemon=True,
            )
            stdin_writer.start()

        timed_out = False
        try:
            returncode = proc.wait(timeout=spec.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(proc)
            returncode = proc.wait()
        except BaseException:
            _kill_process_group(proc)
            proc.wait()
            raise
        finally:
            if stdin_writer is not None:
                stdin_writer.join(timeout=1.0)
            out_reader.join(timeout=2.0)
            err_reader.join(timeout=2.0)
            proc.stdout.close()
            proc.stderr.close()

        return ExecResult(
            exit_code=returncode,
            stdout="".join(stdout_chunks),
            stderr="".join(stderr_chunks),
            timed_out=timed_out,
            duration_seconds=round(time.monotonic() - started, 4),
        )

    def pause(self, sandbox_id: str) -> SandboxInfo:
        with self._state_lock():
            data = self._read_meta(sandbox_id)
            if data is None or SandboxState(str(data["state"])) is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            data = self._refresh_meta(sandbox_id, data)
            if bool(data.get("leased", False)):
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is leased and cannot pause")
            state = SandboxState(str(data["state"]))
            if state is not SandboxState.RUNNING:
                raise SandboxStateError(f"sandbox {sandbox_id!r} cannot pause from state {state}")
            data["state"] = SandboxState.PAUSED.value
            data["updated_at"] = _format_dt(self._now())
            self._write_meta(sandbox_id, data)
            return self._info_from_meta(data)

    def resume(self, sandbox_id: str) -> SandboxInfo:
        with self._state_lock():
            data = self._read_meta(sandbox_id)
            if data is None or SandboxState(str(data["state"])) is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            data = self._refresh_meta(sandbox_id, data)
            state = SandboxState(str(data["state"]))
            match state:
                case SandboxState.RUNNING | SandboxState.PROVISIONING:
                    raise SandboxLeaseError(f"sandbox {sandbox_id!r} is already active ({state})")
                case SandboxState.PAUSED:
                    data["state"] = SandboxState.RUNNING.value
                    data["updated_at"] = _format_dt(self._now())
                    self._write_meta(sandbox_id, data)
                    return self._info_from_meta(data)
                case _:
                    raise SandboxStateError(
                        f"sandbox {sandbox_id!r} cannot resume from state {state}"
                    )

    def checkpoint(self, sandbox_id: str, name: str) -> CheckpointRef:
        cp_dir = self._checkpoint_dir(name)
        with self._state_lock():
            if cp_dir.exists():
                raise SandboxStateError(f"checkpoint {name!r} already exists")
            data = self._read_meta(sandbox_id)
            if data is None or SandboxState(str(data["state"])) is SandboxState.DESTROYED:
                raise SandboxNotFoundError(f"sandbox {sandbox_id!r} not found")
            data = self._refresh_meta(sandbox_id, data)
            if bool(data.get("leased", False)):
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is leased and cannot checkpoint")
            state = SandboxState(str(data["state"]))
            if state not in (SandboxState.RUNNING, SandboxState.PAUSED):
                raise SandboxStateError(
                    f"sandbox {sandbox_id!r} cannot checkpoint from state {state}"
                )
            ws_dir = self._workspace_dir(sandbox_id)
            self._checkpoints_dir.mkdir(parents=True, exist_ok=True)
            staging = self._checkpoints_dir / f".tmp-{name}-{uuid.uuid4().hex[:8]}"
            try:
                staging.mkdir(parents=True, exist_ok=True)
                shutil.copytree(ws_dir, staging / "workspace", symlinks=True)
                now = self._now()
                ref = CheckpointRef(
                    name=name,
                    checkpoint_id=f"cp-{uuid.uuid4().hex[:12]}",
                    source_sandbox_id=sandbox_id,
                    created_at=now,
                )
                (staging / "checkpoint.json").write_text(
                    json.dumps(
                        {
                            "name": ref.name,
                            "checkpoint_id": ref.checkpoint_id,
                            "source_sandbox_id": sandbox_id,
                            "created_at": _format_dt(now),
                        }
                    ),
                    encoding="utf-8",
                )
                staging.replace(cp_dir)
                return ref
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise

    def destroy(self, sandbox_id: str, *, expected_generation: int | None = None) -> None:
        ws_dir = self._workspace_dir(sandbox_id)
        with self._state_lock():
            data = self._read_meta(sandbox_id)
            if data is None or SandboxState(str(data["state"])) is SandboxState.DESTROYED:
                return
            current_gen = int(str(data.get("generation", 1)))
            if expected_generation is not None and current_gen != expected_generation:
                return
            if bool(data.get("leased", False)):
                raise SandboxLeaseError(f"sandbox {sandbox_id!r} is leased and cannot destroy")
            if ws_dir.exists():
                shutil.rmtree(ws_dir)
            data["state"] = SandboxState.DESTROYED.value
            data["updated_at"] = _format_dt(self._now())
            self._write_meta(sandbox_id, data)

    def status(self, sandbox_id: str) -> SandboxInfo:
        with self._state_lock():
            data = self._read_meta(sandbox_id)
            if data is None:
                return SandboxInfo(
                    sandbox_id=sandbox_id,
                    state=SandboxState.MISSING,
                    generation=0,
                )
            data = self._refresh_meta(sandbox_id, data)
            return self._info_from_meta(data)

    def list_sandboxes(self, track: str | None = None) -> list[SandboxInfo]:
        with self._state_lock():
            if not self._sandboxes_dir.is_dir():
                return []
            results: list[SandboxInfo] = []
            for entry in sorted(self._sandboxes_dir.iterdir()):
                if not entry.is_dir():
                    continue
                data = self._read_meta(entry.name)
                if data is None:
                    continue
                data = self._refresh_meta(entry.name, data)
                info = self._info_from_meta(data)
                if track is not None and info.track != track:
                    continue
                results.append(info)
            return results


def _feed_stdin(stream: IO[bytes], payload: bytes) -> None:
    try:
        stream.write(payload)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            stream.close()


def _drain_stream(
    fd: int,
    chunks: list[str],
    max_bytes: int,
    on_output: OutputCallback | None,
) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffered = 0
    try:
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                return
            text = decoder.decode(data, final=not data)
            if text:
                if on_output is not None:
                    on_output(text)
                if buffered < max_bytes:
                    remaining = max_bytes - buffered
                    encoded = text.encode("utf-8")
                    if len(encoded) <= remaining:
                        chunks.append(text)
                        buffered += len(encoded)
                    else:
                        chunks.append(encoded[:remaining].decode("utf-8", errors="ignore"))
                        buffered = max_bytes
            if not data:
                return
    finally:
        os.close(fd)


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        proc.kill()
