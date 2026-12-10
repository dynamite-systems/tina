"""`tina dispatch`, `tina run`, `tina status`, and the admission and
introspection commands around them. Two roles, one image.

The typer commands are a thin shell: they parse argv, load config, and turn a
`TinaError` into exit 1. The orchestration lives in `dispatch_track`,
`run_item`, and `status_track`, which take already-built objects so callers
(and tests) can inject a source, an executor, a governor, or execution callbacks.
"""

from __future__ import annotations

import os
import queue
import shlex
import tempfile
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from tina import (
    control,
    doctor,
    executors,
    harness,
    introspect,
    log,
    output,
    prompt,
    sources,
    verify,
)
from tina import validate as admission
from tina.config import Config, ConfigError, TrackConfig
from tina.config import load as load_config
from tina.errors import TinaError
from tina.execution import Capture, PostRun, Runner, Verifier
from tina.executors.base import Executor
from tina.governor import Governor
from tina.models import SWEEP_ITEM, OutcomeReport, OutcomeStatus, RunRecord, WorkItem
from tina.sources.base import Source, count_label, is_truncated

#: Where the config is when no `--config` is given: `TINA_CONFIG`, else
#: `tina.toml` in the working directory. One image, mounted anywhere.
CONFIG_VAR = "TINA_CONFIG"
DEFAULT_CONFIG = Path("tina.toml")

#: Live workers a queue track may have when nothing — `--limit`, the track,
#: the control file — says otherwise. Conservative on purpose.
DEFAULT_LIMIT = 1

#: Tracks one multi-track `dispatch` runs at once. Each track is a handful of
#: tracker and executor calls, so the bound is on open connections, not CPU.
DISPATCH_CONCURRENCY = 4

#: Seconds one track of a multi-track `dispatch` may take before it is counted
#: failed and the call moves on without it.
TRACK_DEADLINE = 300.0

#: Minimum seconds between two queries to one source, across every track in a
#: call. Tracks on one source share its token, and GitHub search allows 30
#: requests a minute per token.
SOURCE_PACING: Mapping[str, float] = {"github": 60 / 30}

logger = log.get_logger("tina")

app = typer.Typer(
    name="tina",
    help="An autonomous factory: claim a work item, run an agent once, record it.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)

TrackOption = Annotated[str, typer.Option("--track", help="Track table in the config.")]
ConfigOption = Annotated[
    Path | None,
    typer.Option(
        "--config", help=f"Path to the TOML config file. Default: ${CONFIG_VAR}, else tina.toml."
    ),
]


def _config_path(given: Path | None) -> Path:
    if given is not None:
        return given
    return Path(os.environ.get(CONFIG_VAR) or DEFAULT_CONFIG)


def _version_callback(value: bool) -> None:
    """Print the version and stop before any config is loaded.

    The module is imported and read through, rather than binding `__version__`
    at import time, so the value stays correct when tests reload `tina`.
    """
    if value:
        import tina

        typer.echo(f"tina {tina.__version__}")
        raise typer.Exit()


@app.callback()
def _global_options(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="Show tina version."
        ),
    ] = False,
) -> None:
    """An autonomous factory: claim a work item, run an agent once, record it."""


@app.command()
def dispatch(
    track: Annotated[
        list[str],
        typer.Option(
            "--track", help="Track table in the config. Repeat to dispatch several tracks."
        ),
    ],
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            help="Cap on live workers. Lowers the track's or the control file's cap; "
            f"with none of the three set, {DEFAULT_LIMIT}.",
        ),
    ] = None,
    config: ConfigOption = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview the matched items without enqueueing anything."),
    ] = False,
) -> None:
    """Run the source query and enqueue workers up to the effective cap.

    With several `--track`s, each track is isolated: one that fails is logged
    and the rest still dispatch, and the call exits 1 if any failed.
    """
    names = list(dict.fromkeys(track))
    with _exit_on_tina_error("dispatch"):
        loaded = load_config(_config_path(config))
        if len(names) == 1:
            dispatch_track(loaded, names[0], limit, dry_run=dry_run)
            return
        failed = dispatch_tracks(loaded, names, limit, dry_run=dry_run)
    if failed:
        raise typer.Exit(code=1)


@app.command()
def run(
    track: TrackOption,
    item: Annotated[
        str | None,
        typer.Option("--item", help="Tracker identifier of the work item. Sweep tracks take none."),
    ] = None,
    config: ConfigOption = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help="Run on this model instead of the track's own, for trying one out.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Preview the run without claiming the item or running the agent.",
        ),
    ] = False,
) -> None:
    """Claim one work item, run the agent, record the outcome."""
    with _exit_on_tina_error("run"):
        run_item(load_config(_config_path(config)), track, item, dry_run=dry_run, model=model)


@app.command()
def status(
    track: TrackOption,
    config: ConfigOption = None,
) -> None:
    """Report how many items are waiting and how many workers hold."""
    with _exit_on_tina_error("status"):
        status_track(load_config(_config_path(config)), track)


@app.command()
def tracks(
    config: ConfigOption = None,
    format: Annotated[
        Literal["text", "json"],
        typer.Option("--format", help="text: one name per line; json: one object per track."),
    ] = "text",
) -> None:
    """List the configured tracks, so infrastructure can be derived from the same file."""
    with _exit_on_tina_error("tracks"):
        loaded = load_config(_config_path(config))
        text = (
            introspect.tracks_json(loaded) if format == "json" else introspect.tracks_text(loaded)
        )
        typer.echo(text, nl=False)


@app.command(name="config-options")
def config_options(
    format: Annotated[
        Literal["text", "markdown", "json"],
        typer.Option("--format", help="text, markdown (a table), or json (JSON Schema)."),
    ] = "text",
) -> None:
    """Explain every track key: type, default, and meaning, from the schema itself."""
    renderers = {
        "text": introspect.options_text,
        "markdown": introspect.options_markdown,
        "json": introspect.options_json,
    }
    typer.echo(renderers[format](), nl=False)


@app.command()
def validate(
    config: ConfigOption = None,
    track: Annotated[
        str | None,
        typer.Option("--track", help="Scope the skill checks to one track."),
    ] = None,
) -> None:
    """Check the config and every track skill statically. Exit 1 on any error."""
    log.configure()
    report = admission.validate(_config_path(config), only=track)
    for error in report.errors:
        output.error(error)
    for line in report.summary:
        typer.echo(line, err=True)
    for warning in report.warnings:
        typer.echo(typer.style("warning: ", fg=output.DRY_RUN) + warning, err=True)
    logger.info(
        "validated",
        extra={"errors": len(report.errors), "warnings": len(report.warnings)},
    )
    if not report.ok:
        raise typer.Exit(code=1)


@app.command(name="doctor")
def doctor_command(
    config: ConfigOption = None,
    track: Annotated[
        str | None,
        typer.Option("--track", help="Probe one track's source instead of all of them."),
    ] = None,
    skip_models: Annotated[
        bool,
        typer.Option(
            "--skip-models",
            help="Do not run the harness once per listed model (each probe is one model call).",
        ),
    ] = False,
) -> None:
    """Probe the deployment: credentials, queries, harness, models, executor, control.

    Writes nothing to any tracker. The model probes run the harness with a
    trivial prompt, one per model in `models`.
    """
    log.configure()
    checks = doctor.diagnose(_config_path(config), only=track, probe_models=not skip_models)
    for check in checks:
        output.check(check.name, check.ok, check.detail)
        logger.info("doctor", extra={"check": check.name, "ok": check.ok, "detail": check.detail})
    if not all(check.ok for check in checks):
        raise typer.Exit(code=1)


@contextmanager
def _exit_on_tina_error(command: str) -> Iterator[None]:
    """Exit 1 for Tina's own failures — and only those.

    An agent reporting `failed` never lands here: that is an outcome, not a
    process failure, so the run still exits 0.

    Both halves of the boundary fire: the JSON record on stdout for whatever is
    collecting runs, and the human block on stderr for whoever ran the command.
    """
    log.configure()
    try:
        yield
    except TinaError as exc:
        logger.error(str(exc), extra={"command": command})
        output.error(str(exc), exc.cause, exc.fix)
        raise typer.Exit(code=1) from None


def dispatch_track(
    config: Config,
    track_name: str,
    limit: int | None = None,
    source: Source | None = None,
    executor: Executor | None = None,
    dry_run: bool = False,
    governor: Governor | None = None,
    *,
    policy: control.LoadedPolicy | None = None,
    pace: Callable[[str], None] | None = None,
) -> None:
    """Query, take up to the effective limit, enqueue one worker each.

    The dispatcher never runs an agent and never claims — workers claim, so a
    dispatcher that dies mid-loop leaves nothing stuck.

    Policy is read here and nowhere else (ADR-011 I1): the worker never sees
    the control file, so an in-flight run completes with the control plane
    unavailable. Paused exits before the source is even built — a kill switch
    must not depend on tracker credentials.

    `dry_run` moves the boundary to the last step only: the real source is built
    and the real query runs against the live tracker, but no executor is ever
    constructed. That a preview enqueues nothing follows from the absence of an
    executor, not from a branch inside the loop that nobody took. The one thing
    it therefore cannot report is a `cloudrun` executor with no
    `[executors.cloudrun]` table — a table that is present but incomplete still
    fails at config load, whichever mode this runs in. Having no executor, it
    also cannot count in-flight workers, so it assumes zero and says so.

    The budget is `max(0, ceiling − in flight)` (ADR-016), where the ceiling
    is the lowest of `--limit`, the track's own `max_concurrency`, and the
    control file's — except that a track declaring its own cap opted out of
    the control file's knob, so only `--limit` lowers it further. The ceiling
    caps live workers, not launches per call, or a 15-minute scheduler
    multiplies the knob by every hour a worker runs. Items already in flight
    are skipped rather than re-enqueued — the dedupe `claim = "none"` needs.

    A `governor`, when the deployment supplies one, may lower the ceiling
    further for this cycle and is told what the cycle did afterwards. Tina
    ships none; a governor that raises is treated as absent for the cycle.

    `policy` is the control policy already read for this call, when a caller
    dispatching several tracks read it once for all of them. `pace`, when
    given, is called with the track's source name right before the query.

    The control file's `max_in_flight` and `max_launches`, when set, bound the
    call as a whole (see `_fleet`); with one track they lower its budget.
    """
    if policy is None:
        policy = control.load(config.control_path())
    plan = _plan_track(config, track_name, limit, source, executor, dry_run, governor, policy, pace)
    if plan is None:
        return
    ((granted, bound),) = _fleet([plan], policy, 0).values()
    plan.launch(plan.executor, granted, bound)


def dispatch_tracks(
    config: Config,
    track_names: Sequence[str],
    limit: int | None = None,
    *,
    sources: Mapping[str, Source] | None = None,
    executor: Executor | None = None,
    dry_run: bool = False,
    governor: Governor | None = None,
    concurrency: int = DISPATCH_CONCURRENCY,
    deadline: float = TRACK_DEADLINE,
    pacing: Mapping[str, float] = SOURCE_PACING,
    clock: Callable[[], float] = time.time,
) -> list[str]:
    """`dispatch_track` for several tracks in one call. Returns the failed ones.

    The control policy is read once, here: paused exits each track before any
    source is built, exactly as a single dispatch does. Each track then runs
    in its own thread, at most `concurrency` at a time, inside its own error
    handling and `deadline`. A track that raises — a disabled or unknown one
    included — or overruns its deadline logs one error record naming it and the
    rest carry on; the caller decides what a nonempty result means. An
    overrunning track's thread is abandoned, not stopped: it holds no slot,
    does not keep the process alive, and enqueues nothing more.

    Queries to one source are spaced `pacing[source]` seconds apart across
    all tracks, so tracks sharing a token stay inside its search limit.

    A dry run takes one track at a time, so each preview block prints whole.

    The governor, when given, is asked per track as in `dispatch_track`, and
    from several threads: it must be safe to call concurrently.

    Every track shares one executor, and in-flight workers are counted inside
    its `snapshot` when it has one, so tracks on a shared job cost one listing.

    Dispatch runs in two passes. The first counts in-flight workers and runs
    each track's query. Then `_fleet` grants launches across the tracks that
    planned, round-robin from a starting track picked from `clock`, and the
    second pass enqueues them.
    """
    policy = control.load(config.control_path())
    pacer = _Pacer(pacing)
    given = {_canonical(config, name): source for name, source in (sources or {}).items()}
    if executor is None and not dry_run and not policy.paused:
        executor = _shared_executor(config)

    plans: dict[str, _Plan] = {}
    counts: dict[str, int | None] = {}

    def plan(name: str, expired: Callable[[], bool]) -> None:
        planned = _plan_track(
            config,
            name,
            limit,
            given.get(name),
            _Cancellable(config, executor, expired, partial(counts.__setitem__, name)),
            dry_run,
            governor,
            policy,
            pacer.wait,
        )
        if planned is not None:
            plans[name] = planned

    names = list(dict.fromkeys(_canonical(config, name) for name in track_names))
    snapshot = getattr(executor, "snapshot", None)
    with snapshot() if callable(snapshot) else nullcontext():
        isolated = _isolated(names, plan, 1 if dry_run else concurrency, deadline)
    ready = [name for name in names if name in plans and name not in isolated]
    if ready:
        start = _rotation(clock(), len(ready))
        unplanned = [counts[name] for name in names if name in isolated and name in counts]
        grants = _fleet([plans[name] for name in ready], policy, start, unplanned)

        def launch(name: str, expired: Callable[[], bool]) -> None:
            granted, bound = grants[name]
            plans[name].launch(_Cancellable(config, executor, expired), granted, bound)

        isolated |= _isolated([*ready[start:], *ready[:start]], launch, concurrency, deadline)
    failed = [name for name in names if name in isolated]
    logger.info("dispatch complete", extra={"tracks": len(names), "failed": failed})
    return failed


def _canonical(config: Config, name: str) -> str:
    """The track's table key, so one track named twice in two casings runs once.
    An unknown name stays as given and fails in its own slot."""
    try:
        return config.track(name).name
    except ConfigError:
        return name


def _shared_executor(config: Config) -> Executor | None:
    """The executor every track of the call uses, or None when it cannot be
    built, so each track builds its own and fails with the reason."""
    try:
        return executors.build(config)
    except TinaError:
        return None


def _isolated(
    names: list[str],
    work: Callable[[str, Callable[[], bool]], None],
    concurrency: int,
    deadline: float,
) -> set[str]:
    """Run `work(name, expired)` per name, at most `concurrency` at once, each
    bounded by `deadline` seconds. Returns the names that raised or overran.

    The threads are daemons, so a track stuck past its deadline cannot hold
    the process open after every other track is done. `expired()` turns true
    once the track's deadline has passed.
    """
    done: queue.Queue[tuple[str, Exception | None]] = queue.Queue()
    pending = deque(names)
    running: dict[str, float] = {}
    failed: set[str] = set()

    def target(name: str, due: float) -> None:
        try:
            work(name, lambda: time.monotonic() >= due)
        except Exception as exc:
            done.put((name, exc))
        else:
            done.put((name, None))

    while pending or running:
        while pending and len(running) < max(concurrency, 1):
            name = pending.popleft()
            running[name] = time.monotonic() + deadline
            threading.Thread(
                target=target, args=(name, running[name]), name=f"dispatch-{name}", daemon=True
            ).start()
        try:
            name, exc = done.get(timeout=max(0.0, min(running.values()) - time.monotonic()))
        except queue.Empty:
            now = time.monotonic()
            for name, due in list(running.items()):
                if due <= now:
                    del running[name]
                    failed.add(name)
                    _track_failed(
                        name,
                        TinaError(
                            f"track {name!r} did not finish within {deadline:g}s",
                            fix="Check the track's source and executor; the next call retries it.",
                        ),
                    )
            continue
        if name not in running:
            continue  # finished after its deadline was already counted
        del running[name]
        if exc is not None:
            failed.add(name)
            _track_failed(name, exc)
    return failed


def _track_failed(name: str, exc: Exception) -> None:
    """One structured record per failed track, plus the human block on stderr."""
    message = str(exc) or type(exc).__name__
    logger.error(message, extra={"command": "dispatch", "track": name, "error": type(exc).__name__})
    if isinstance(exc, TinaError):
        output.error(message, exc.cause, exc.fix)
    else:
        output.error(f"track {name!r}: {message}")


class _Cancellable:
    """The executor for one track of a multi-track dispatch. Refuses to enqueue
    once the track's deadline has passed, and builds the configured executor
    only on first use, so a dry run never constructs one."""

    def __init__(
        self,
        config: Config,
        executor: Executor | None,
        expired: Callable[[], bool],
        counted: Callable[[int | None], None] = lambda count: None,
    ):
        self._config = config
        self._executor = executor
        self._expired = expired
        self._counted = counted

    def _real(self) -> Executor:
        if self._executor is None:
            self._executor = executors.build(self._config)
        return self._executor

    def enqueue(self, track: str, item_id: str | None = None) -> None:
        if self._expired():
            raise TinaError(f"track {track!r} passed its deadline; not enqueueing")
        self._real().enqueue(track, item_id)

    def run_url(self) -> str | None:
        return self._real().run_url()

    def running(self, track: str) -> list[str]:
        self._counted(None)
        found = self._real().running(track)
        self._counted(len(found))
        return found


class _Pacer:
    """Space calls sharing a key at least `intervals[key]` seconds apart.

    Each caller reserves the next free slot under the lock and sleeps outside
    it, so concurrent tracks on one source queue up rather than burst.
    """

    def __init__(
        self,
        intervals: Mapping[str, float],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._intervals = intervals
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def wait(self, key: str) -> None:
        interval = self._intervals.get(key, 0.0)
        if interval <= 0:
            return
        with self._lock:
            now = self._clock()
            slot = max(now, self._next.get(key, now))
            self._next[key] = slot + interval
        if slot > now:
            self._sleep(slot - now)


def _governed(
    governor: Governor | None, track: str, ceiling: int, in_flight: int, origin: str
) -> tuple[int, str]:
    """The governor's cap for the cycle, clamped to the ceiling, or the ceiling."""
    if governor is None:
        return ceiling, origin
    try:
        cap = governor.cap(track, ceiling, in_flight)
    except Exception as exc:
        logger.warning(
            "governor failed; using the ceiling", extra={"track": track, "error": str(exc)}
        )
        return ceiling, origin
    if cap is None or max(cap, 0) >= ceiling:
        return ceiling, origin
    return max(cap, 0), "governor"


def _report_to_governor(governor: Governor | None, track: str, **facts: int) -> None:
    if governor is None:
        return
    try:
        governor.record(track, **facts)
    except Exception as exc:
        logger.warning("governor record failed", extra={"track": track, "error": str(exc)})


def _query_for(track: TrackConfig, source: Source) -> str:
    """The track's query — its own, or the one its connector builds from the
    track's options when the track sets none (ADR-019 `build_query`)."""
    if track.query:
        return track.query
    build = getattr(source, "build_query", None)
    built = build() if callable(build) else None
    if not built:
        raise ConfigError(
            f"track {track.name!r} sets no query and its source offers no build_query",
            fix="Set query on the track, or give the connector the options it builds one from.",
        )
    return str(built)


def _require_enabled(config: Config, track: TrackConfig) -> None:
    """A disabled track refuses loudly, in every mode.

    A silent no-op would look identical to an empty backlog, which is the
    wrong thing to be ambiguous about.
    """
    if not track.enabled:
        raise ConfigError(
            f"{config.path}: track {track.name!r} is disabled (enabled = false)",
            fix=f"Set enabled = true in [{track.name}], or drop the key.",
        )


def _effective_limit(
    limit: int | None, track: TrackConfig, policy: control.LoadedPolicy
) -> tuple[int, str]:
    """The cap on live workers and which knob set it.

    A track's own `max_concurrency` wins over the control file's: the file is
    the fleet knob, and a track that declares its own throughput opted out of
    it (`paused` still stops it). `--limit` can only lower whichever applies.
    With nothing set anywhere, `DEFAULT_LIMIT`. The origin names which bound
    won, so a cycle that launched fewer workers than expected is explainable
    from the dispatch record alone.
    """
    if track.max_concurrency is not None:
        ceiling, origin = track.max_concurrency, "track max_concurrency"
    elif policy.max_concurrency is not None:
        ceiling, origin = policy.max_concurrency, "max_concurrency"
    else:
        ceiling, origin = None, "default"
    if limit is not None and (ceiling is None or limit < ceiling):
        return limit, "--limit"
    if ceiling is None:
        return DEFAULT_LIMIT, origin
    return ceiling, origin


def _paused_dispatch(track: TrackConfig, policy: control.LoadedPolicy, dry_run: bool) -> None:
    """Exit 0 before any source query. A paused factory is working as intended.

    The message is `would pause`, never `dispatch paused`, when previewing —
    the same message discipline the other previews keep. A preview that
    ignored the kill switch would mislead in the one situation a preview
    matters most.
    """
    if not dry_run:
        logger.info("dispatch paused", extra={"track": track.name, "control_origin": policy.origin})
        return
    logger.info(
        "would pause",
        extra={"track": track.name, "control_origin": policy.origin, "dry_run": True},
    )
    output.dry_run_header()
    output.would(f"Would exit paused — control policy from {policy.origin}; no query would run")
    output.dry_run_footer(action="exit paused without querying")


def _plan_track(
    config: Config,
    track_name: str,
    limit: int | None,
    source: Source | None,
    executor: Executor | None,
    dry_run: bool,
    governor: Governor | None,
    policy: control.LoadedPolicy,
    pace: Callable[[str], None] | None,
) -> _Plan | None:
    """Everything a dispatch does before its first enqueue, or None when the
    track has nothing to launch: paused, or a dry run already previewed."""
    track = config.track(track_name)
    _require_enabled(config, track)
    if policy.paused:
        _paused_dispatch(track, policy, dry_run)
        return None
    if track.mode == "sweep":
        return _plan_sweep(config, track, policy, executor, dry_run, governor)

    effective, limit_origin = _effective_limit(limit, track, policy)
    source = source or sources.build(track, config=config)
    query = _query_for(track, source)
    if dry_run:
        if pace is not None:
            pace(track.source or "")
        _preview(config, track, source.query(query), limit, effective, limit_origin, policy)
        return None

    executor = executor or executors.build(config)
    in_flight = executor.running(track.name)
    cap, cap_origin = _governed(governor, track.name, effective, len(in_flight), limit_origin)
    budget = max(0, cap - len(in_flight))
    if pace is not None:
        pace(track.source or "")
    items = source.query(query)
    return _QueuePlan(
        config=config,
        track=track,
        executor=executor,
        governor=governor,
        in_flight=in_flight,
        budget=budget,
        items=items,
        fields={
            "track": track.name,
            "limit": limit,
            "effective_limit": cap,
            "limit_origin": cap_origin,
            "ceiling": effective,
            "in_flight": len(in_flight),
            "budget": budget,
            "matched": len(items),
        },
        facts={
            "ceiling": effective,
            "cap": cap,
            "in_flight": len(in_flight),
            "budget": budget,
            "matched": len(items),
        },
    )


def _plan_sweep(
    config: Config,
    track: TrackConfig,
    policy: control.LoadedPolicy,
    executor: Executor | None,
    dry_run: bool,
    governor: Governor | None = None,
) -> _Plan | None:
    """One worker with no item. No source, no query.

    `--limit` does not apply: a sweep has no queue to take more of, and the
    skill discovers its own work. The control file still gates it — a sweep
    launch counts as one worker, so `max_concurrency = 0` launches nothing —
    and so does a sweep worker still in flight, or an hour-long sweep on a
    15-minute scheduler stacks four deep (ADR-016). A governor is asked and
    told as on any cycle (ADR-017), with a ceiling of that one worker; no
    query runs, so it hears that nothing matched.
    """
    if policy.max_concurrency is not None and policy.max_concurrency < 1:
        workers, limit_origin = 0, "max_concurrency"
    else:
        workers, limit_origin = 1, "sweep"
    if dry_run:
        fields = _sweep_dispatch_fields(
            track.name, workers, limit_origin, in_flight=0, ceiling=workers, cap=workers
        )
        logger.info("dispatching", extra=fields | {"dry_run": True})
        _preview_sweep(config, track, workers, policy)
        return None

    executor = executor or executors.build(config)
    in_flight = executor.running(track.name)
    ceiling = workers
    cap, limit_origin = _governed(governor, track.name, ceiling, len(in_flight), limit_origin)
    workers = min(cap, 1)
    if workers and in_flight:
        workers, limit_origin = 0, "in_flight"
    return _SweepPlan(
        config=config,
        track=track,
        executor=executor,
        governor=governor,
        in_flight=in_flight,
        budget=workers,
        fields=_sweep_dispatch_fields(
            track.name, workers, limit_origin, len(in_flight), ceiling=ceiling, cap=cap
        ),
        facts={
            "ceiling": ceiling,
            "cap": cap,
            "in_flight": len(in_flight),
            "budget": workers,
            "matched": 0,
        },
    )


@dataclass
class _QueuePlan:
    """A queue track counted and queried, waiting for its share of the fleet."""

    config: Config
    track: TrackConfig
    executor: Executor
    governor: Governor | None
    in_flight: list[str]
    budget: int
    fields: dict[str, Any]
    facts: dict[str, int]
    items: list[WorkItem]

    @property
    def wanted(self) -> int:
        running = set(self.in_flight)
        return min(self.budget, sum(1 for item in self.items if item.id not in running))

    def launch(self, executor: Executor, granted: int, bound: str | None) -> None:
        budget = self.budget if bound is None else granted
        fields = (
            self.fields
            if bound is None
            else self.fields
            | {
                "budget": granted,
                "limit_origin": bound,
            }
        )
        logger.info("dispatching", extra=fields)
        running = set(self.in_flight)
        launched = 0
        try:
            for item in self.items:
                if launched >= budget:
                    break
                if item.id in running:
                    logger.info(
                        "already in flight",
                        extra=_item_fields(self.track.name, item, self.config.executor),
                    )
                    continue
                executor.enqueue(self.track.name, item.id)
                logger.info(
                    "enqueued", extra=_item_fields(self.track.name, item, self.config.executor)
                )
                launched += 1
        finally:
            _report_to_governor(
                self.governor,
                self.track.name,
                **self.facts | {"budget": budget, "launched": launched},
            )


@dataclass
class _SweepPlan:
    """A sweep track counted, waiting for its share of the fleet."""

    config: Config
    track: TrackConfig
    executor: Executor
    governor: Governor | None
    in_flight: list[str]
    budget: int
    fields: dict[str, Any]
    facts: dict[str, int]

    @property
    def wanted(self) -> int:
        return self.budget

    def launch(self, executor: Executor, granted: int, bound: str | None) -> None:
        workers = self.budget if bound is None else granted
        fields = (
            self.fields
            if bound is None
            else self.fields
            | {
                "workers": granted,
                "limit_origin": bound,
            }
        )
        logger.info("dispatching", extra=fields)
        launched = 0
        try:
            if workers:
                executor.enqueue(self.track.name)
                logger.info("enqueued", extra=_sweep_fields(self.track.name, self.config.executor))
                launched = 1
            elif self.in_flight:
                logger.info(
                    "already in flight", extra=_sweep_fields(self.track.name, self.config.executor)
                )
        finally:
            _report_to_governor(
                self.governor,
                self.track.name,
                **self.facts | {"budget": workers, "launched": launched},
            )


type _Plan = _QueuePlan | _SweepPlan


def _fleet(
    plans: Sequence[_Plan],
    policy: control.LoadedPolicy,
    start: int,
    unplanned: Sequence[int | None] = (),
) -> dict[str, tuple[int, str | None]]:
    """Launches per track under the fleet bounds, and the bound that cut it.

    `max_in_flight` caps live workers across every track of the call, a
    track's own `max_concurrency` included; `max_launches` caps enqueues per
    call. Launches go one per track per pass, round-robin from `plans[start]`,
    so early tracks cannot take the whole budget. Leftovers wait for the next
    call, which recounts from live state. Unset bounds grant every track what
    it wants.

    `unplanned` holds the in-flight counts of tracks that failed after
    counting, which still occupy the fleet, and None for a track whose count
    failed. An unknown count fails the fleet cap closed: nothing launches.
    """
    in_flight = sum(len(plan.in_flight) for plan in plans) + sum(
        count for count in unplanned if count is not None
    )
    uncounted = sum(1 for count in unplanned if count is None)
    fleet_room = None
    if policy.max_in_flight is not None:
        fleet_room = 0 if uncounted else max(0, policy.max_in_flight - in_flight)
    bounds = [
        (room, name)
        for room, name in ((fleet_room, "max_in_flight"), (policy.max_launches, "max_launches"))
        if room is not None
    ]
    granted = {plan.track.name: 0 for plan in plans}
    wanted = {plan.track.name: plan.wanted for plan in plans}
    if not bounds:
        return {name: (want, None) for name, want in wanted.items()}
    room, bound = min(bounds)
    order = [plan.track.name for plan in [*plans[start:], *plans[:start]]]
    while room > 0 and any(granted[name] < wanted[name] for name in order):
        for name in order:
            if room > 0 and granted[name] < wanted[name]:
                granted[name] += 1
                room -= 1
    logger.info(
        "fleet budget",
        extra={
            "max_in_flight": policy.max_in_flight,
            "max_launches": policy.max_launches,
            "in_flight": in_flight,
            "uncounted": uncounted,
            "wanted": sum(wanted.values()),
            "granted": sum(granted.values()),
            "start": order[0] if order else "",
        },
    )
    return {
        name: (granted[name], bound if granted[name] < wanted[name] else None) for name in order
    }


def _rotation(now: float, tracks: int) -> int:
    """The starting track for a call: a hash of the call's minute, so the
    start moves between calls without any state kept between them."""
    if tracks < 1:
        return 0
    return zlib.crc32(str(int(now // 60)).encode()) % tracks


def _sweep_dispatch_fields(
    track: str, workers: int, limit_origin: str, in_flight: int, ceiling: int, cap: int
) -> dict[str, Any]:
    """The sweep `dispatching` record, one shape across real and dry runs.

    The ceiling and the cap are separate fields, as on a queue track
    (ADR-017), so a sweep the governor held is told apart from one a human
    held.
    """
    return {
        "track": track,
        "mode": "sweep",
        "workers": workers,
        "limit_origin": limit_origin,
        "ceiling": ceiling,
        "effective_limit": cap,
        "in_flight": in_flight,
    }


def _preview_in_flight(config: Config) -> None:
    """Admit the zero a preview assumes, when it is an assumption at all.

    A dry run builds no executor, so it cannot count in-flight workers.
    Local workers finish inside `enqueue`, making zero exact and the line
    noise; any other executor would have been asked over an API.
    """
    if config.executor != "local":
        output.would(
            f"Would assume 0 workers in flight — counting them would call the {config.executor} API"
        )


def _preview_sweep(
    config: Config, track: TrackConfig, workers: int, policy: control.LoadedPolicy
) -> None:
    """The dry-run half of a sweep dispatch: same verdict, no executor."""
    output.dry_run_header()
    if policy.origin != "defaults":
        throttle = "unset" if policy.max_concurrency is None else policy.max_concurrency
        output.would(
            f"Would apply control policy from {policy.origin}: max_concurrency {throttle},"
            f" sweep workers {workers}"
        )
    _preview_in_flight(config)
    if workers:
        output.would(f"Would enqueue one sweep worker via {config.executor} — no query would run")
        logger.info(
            "would enqueue",
            extra=_sweep_fields(track.name, config.executor) | {"dry_run": True},
        )
    output.dry_run_footer()


def _sweep_fields(track: str, executor: str) -> dict[str, str]:
    """The per-item stdout schema, with the stable sweep marker as the item."""
    return {"track": track, "item": SWEEP_ITEM, "url": "", "executor": executor}


def _item_fields(track: str, item: WorkItem, executor: str) -> dict[str, str]:
    """The per-item stdout schema, shared by `enqueued` and `would enqueue`.

    One function so the two lines cannot drift: anything parsing the log by
    field keeps working across both modes.
    """
    return {
        "track": track,
        "item": item.id,
        "url": str(item.url or ""),
        "executor": executor,
    }


def _preview(
    config: Config,
    track: TrackConfig,
    items: list[WorkItem],
    limit: int | None,
    effective: int,
    limit_origin: str,
    policy: control.LoadedPolicy,
) -> None:
    """The dry-run half: same query, same fields, no executor and no enqueue.

    The message is `would enqueue`, never `enqueued`, so a collector filtering
    on `message` can never count a preview as a real dispatch. The `dry_run`
    marker is added only here, so a normal dispatch carries no such key at all.

    The policy line appears only when a control plane is configured: with
    defaults there is no policy to report, and the preview stays byte-for-byte
    what it was before the control plane existed. The in-flight line follows
    the same discipline: it appears only when the assumption could be wrong —
    counting non-local workers is an API call a dry run never makes, whereas
    local workers are synchronous and zero is exact.
    """
    logger.info(
        "dispatching",
        extra={
            "track": track.name,
            "limit": limit,
            "effective_limit": effective,
            "limit_origin": limit_origin,
            "in_flight": 0,
            "budget": max(effective, 0),
            "matched": len(items),
            "dry_run": True,
        },
    )
    output.dry_run_header()
    if policy.origin != "defaults":
        throttle = "unset" if policy.max_concurrency is None else policy.max_concurrency
        output.would(
            f"Would apply control policy from {policy.origin}: max_concurrency {throttle},"
            f" effective limit {effective} (from {limit_origin})"
        )
    _preview_in_flight(config)
    for item in items[: max(effective, 0)]:
        line = f"Would enqueue {item.id} via {config.executor}"
        output.would(f"{line} — {item.title}" if item.title else line)
        logger.info(
            "would enqueue",
            extra=_item_fields(track.name, item, config.executor) | {"dry_run": True},
        )
    output.dry_run_footer(f"{count_label(items)} items matched (limit {effective}).")


def status_track(config: Config, track_name: str, source: Source | None = None) -> None:
    """Two counts off two tracker queries. Reads no local state and writes nothing.

    The counts are two halves of one question: the same configured query, once
    as `dispatch` runs it and once with its unclaimed clause inverted by the
    adapter. Nothing is claimed and no executor is ever constructed — which is
    the guarantee, since there is no call here that could do either.
    """
    track = config.track(track_name)
    if track.mode == "sweep":
        raise ConfigError(
            f"{config.path}: track {track.name!r} is a sweep track — there is no queue to count",
            fix="Status reads the source query; sweep tracks have none.",
        )
    source = source or sources.build(track, config=config)
    query = _query_for(track, source)

    unclaimed = source.query(query)
    in_flight = source.claimed(query)

    logger.info(
        "status",
        extra={
            "track": track.name,
            "matched": len(unclaimed),
            "in_flight": len(in_flight),
            "truncated": is_truncated(unclaimed) or is_truncated(in_flight),
        },
    )
    output.counts(
        f"Track {track.name}",
        {"unclaimed": count_label(unclaimed), "in flight": count_label(in_flight)},
    )


def run_item(
    config: Config,
    track_name: str,
    item_id: str | None,
    source: Source | None = None,
    executor: Executor | None = None,
    dry_run: bool = False,
    model: str | None = None,
    *,
    runner: Runner | None = None,
    verifier: Verifier | None = None,
    capture: Capture | None = None,
    post_run: PostRun | None = None,
) -> RunRecord | None:
    """Claim one item, run the agent once, verify, record.

    `item_id` is required exactly when the track has a queue: a sweep track
    takes none and refuses one, since there is no source to fetch it from.

    `model` runs this one execution on a model other than the track's own —
    for trying a model out without editing the config. It is subject to the
    same rules as the track's: the harness command must reference `{model}`,
    and the model must be in `models` when the deployment lists any.

    Returns the record it logged. Every agent outcome is a successful run — the
    outcome is data, not a process failure — so this never signals via an
    exception unless Tina itself or a supplied callback raises.

    Execution callbacks default at call time to `harness.run`, `verify.verify`,
    and `harness.capture`. The runner and capture run inside the temporary
    workspace; verification follows its cleanup, before recording and write-back.
    No callback runs on a preview or an early return. Callback exceptions propagate.

    `post_run` has no default. When given, it runs once for every queue run
    that claimed its item, after the record and write-back, with the record —
    or, for a run error, a `failed` record standing in for it. It is
    best-effort like write-back: an exception from it is logged and never
    changes the outcome or replaces a run error.

    A failure after a successful claim is still a Tina failure and still raises,
    but first leaves a `run error` record and applies `on_failure` to the item
    (`_run_error`). The skill is read before the claim, so a missing skill fails
    with nothing written to the tracker.

    The executor is built only to ask `run_url()` — the worker's own log link,
    which the record carries for every outcome. Nothing is enqueued here, and
    construction is deliberately cheap: no client exists until an enqueue.

    `dry_run` returns `None`, because a preview produced no run and there is no
    record to hand back. The prefix up to the claim is executed for real, so
    the preview's fidelity comes from doing the read-only work rather than
    from describing it.
    """
    started = time.monotonic()
    track = _with_model(config, config.track(track_name), model)
    _require_enabled(config, track)
    runner = harness.run if runner is None else runner
    capture = harness.capture if capture is None else capture

    if track.mode == "sweep":
        if item_id is not None:
            raise ConfigError(
                f"{config.path}: track {track.name!r} is a sweep track and takes no --item",
                fix="Drop --item; a sweep run has no work item.",
            )
        return _run_sweep(
            config,
            track,
            executor,
            dry_run,
            started,
            runner=runner,
            verifier=verify.verify if verifier is None else verifier,
            capture=capture,
        )
    if item_id is None:
        raise ConfigError(
            f"{config.path}: track {track.name!r} runs from a queue and needs --item",
            fix='Pass --item <id>, or set mode = "sweep" on the track.',
        )

    source = source or sources.build(track, config=config)
    query = _query_for(track, source)

    item = source.get(item_id)
    if dry_run:
        _preview_run(config, track, source, item, started, query)
        return None

    executor = executor or executors.build(config)
    run_url = executor.run_url()

    # The eligibility re-check (ADR-014): between dispatch and worker start the
    # item can be assigned, closed, labeled, or worked by a human. Before any
    # write, for every track — under claim = "none" it is the only guard.
    if not source.matches(item.id, query):
        logger.info("no longer matches", extra={"track": track.name, "item": item.id})
        return _record(
            track.name,
            item.id,
            OutcomeReport(
                outcome=OutcomeStatus.NO_ACTION_NEEDED,
                details="the item no longer matches the track query",
            ),
            exit_code=None,
            started=started,
            run_url=run_url,
        )

    prompt.read_skill(config.track_dir(track))
    if (track.claim != "none" or track.handoff_label) and not source.claim(item):
        logger.info("already claimed", extra={"track": track.name, "item": item.id})
        return _record(
            track.name,
            item.id,
            OutcomeReport(
                outcome=OutcomeStatus.NO_ACTION_NEEDED,
                details="another worker holds this item",
            ),
            exit_code=None,
            started=started,
            run_url=run_url,
        )

    harness_config = config.harness_config()
    try:
        with tempfile.TemporaryDirectory(prefix="tina-") as tmp:
            workdir = Path(tmp)
            text = prompt.build(config.track_dir(track), item, harness.outcome_path(workdir))
            result = runner(harness_config, text, workdir, model=track.model, env=track.env)
            capture(result.session_dir, config.artifacts_path(), item.id)
    except Exception as exc:
        _run_error(track, source, item, "agent", exc, None, None, started, run_url, post_run)
        raise

    try:
        if verifier is not None:
            report = verifier(result.report)
        elif (check := getattr(source, "verify_artifact", None)) is not None:
            report = verify.verify(result.report, check=check)
        else:
            report = verify.verify(result.report)
    except Exception as exc:
        _run_error(
            track,
            source,
            item,
            "verify",
            exc,
            result.report,
            result.exit_code,
            started,
            run_url,
            post_run,
        )
        raise
    record = _record(track.name, item.id, report, result.exit_code, started, run_url)
    _write_back(track, source, item, record)
    _post_run(post_run, track, item, record)
    return record


def _post_run(
    post_run: PostRun | None, track: TrackConfig, item: WorkItem, record: RunRecord
) -> None:
    if post_run is None:
        return
    try:
        post_run(track, item, record)
    except Exception as exc:
        logger.warning(
            "post-run hook failed",
            extra={"item": item.id, "error": f"{type(exc).__name__}: {exc}"},
        )


def _with_model(config: Config, track: TrackConfig, model: str | None) -> TrackConfig:
    """The track with a one-run model override applied, validated like the
    track's own: whitespace is rejected, and the harness must reference
    `{model}` or the override would silently never reach it."""
    if model is None:
        return track
    if not model.strip() or any(c.isspace() for c in model):
        raise ConfigError(f"--model {model!r} must be non-empty and contain no whitespace")
    if not config.harness_config().command.uses("model"):
        raise ConfigError(
            f"{config.path}: --model given but harness {config.harness!r} never references"
            " {model}",
            fix="Add {model} to the harness command, or drop --model.",
        )
    if not config.allows_model(model):
        raise ConfigError(
            f"{config.path}: --model {model!r} is not in `models`"
            f" (listed: {', '.join(config.models)})",
            fix="The override skips the track's choice, not the deployment's list; add the model"
            " to `models` once the provider serves it here.",
        )
    logger.info("model override", extra={"track": track.name, "model": model, "own": track.model})
    return track.model_copy(update={"model": model})


def _run_sweep(
    config: Config,
    track: TrackConfig,
    executor: Executor | None,
    dry_run: bool,
    started: float,
    *,
    runner: Runner,
    verifier: Verifier,
    capture: Capture,
) -> RunRecord | None:
    """Run the agent once with no work item. No source, no claim, no re-check.

    The prompt keeps the skill and the outcome instructions and omits the
    work-item block; verification and the record are the same as any run, with
    the stable sweep marker where the item id would be.
    """
    if dry_run:
        fields: dict[str, Any] = {"dry_run": True, "track": track.name, "item": SWEEP_ITEM}
        output.dry_run_header("no agent will run")
        fields |= _preview_prompt(config, track, None)
        output.dry_run_footer(action="run the sweep agent")
        fields["duration_seconds"] = round(time.monotonic() - started, 3)
        logger.info("would run", extra=fields)
        return None

    executor = executor or executors.build(config)
    run_url = executor.run_url()

    harness_config = config.harness_config()
    with tempfile.TemporaryDirectory(prefix="tina-") as tmp:
        workdir = Path(tmp)
        text = prompt.build(config.track_dir(track), None, harness.outcome_path(workdir))
        result = runner(harness_config, text, workdir, model=track.model, env=track.env)
        capture(result.session_dir, config.artifacts_path(), SWEEP_ITEM)

    report = verifier(result.report)
    return _record(track.name, SWEEP_ITEM, report, result.exit_code, started, run_url)


def _preview_run(
    config: Config,
    track: TrackConfig,
    source: Source,
    item: WorkItem,
    started: float,
    query: str | None = None,
) -> None:
    """The dry-run half of `run_item`: the real read-only prefix, then a plan.

    It stops exactly where the real run stops. When the claim would not
    proceed there is nothing after it to describe, so the preview ends at the
    claim rather than narrating steps that would never happen.

    The message is `would run`, never `run complete`, so a collector filtering
    on `message` can never count a preview as a run. The `dry_run` marker is
    added only here, so a normal run carries no such key at all.
    """
    fields: dict[str, Any] = {"dry_run": True, "track": track.name, "item": item.id}
    output.dry_run_header("nothing will be claimed and no agent will run")

    fields["matches"] = source.matches(item.id, query if query is not None else track.query)
    if not fields["matches"]:
        output.would(
            f"Would not run {item.id} — it no longer matches the track query;"
            f" the run would exit {OutcomeStatus.NO_ACTION_NEEDED}"
        )
        fields["effective_status"] = OutcomeStatus.NO_ACTION_NEEDED
        output.dry_run_footer(action=f"exit {OutcomeStatus.NO_ACTION_NEEDED} without claiming")
        fields["duration_seconds"] = round(time.monotonic() - started, 3)
        logger.info("would run", extra=fields)
        return

    if track.claim == "none" and not track.handoff_label:
        # No claim and no prognosis to preview — the query is the dedupe.
        output.would('Would skip the claim — claim = "none"; dedupe is the query\'s job')
        fields |= _preview_prompt(config, track, item)
        output.dry_run_footer(action=f"run the agent on {item.id}")
        fields["duration_seconds"] = round(time.monotonic() - started, 3)
        logger.info("would run", extra=fields)
        return

    prognosis = source.claim_prognosis(item)
    fields |= {"would_claim": prognosis.would_claim, "holder": prognosis.holder}
    if prognosis.would_claim:
        held = f"held by {prognosis.holder}" if prognosis.holder else "unassigned"
        output.would(f"Would claim {item.id} — {held}")
        fields |= _preview_prompt(config, track, item)
    else:
        output.would(
            f"Would not claim {item.id} — held by {prognosis.holder};"
            f" the run would exit {OutcomeStatus.NO_ACTION_NEEDED}"
        )
        fields["effective_status"] = OutcomeStatus.NO_ACTION_NEEDED
    output.dry_run_footer(action=f"claim {item.id} and run the agent")

    fields["duration_seconds"] = round(time.monotonic() - started, 3)
    logger.info("would run", extra=fields)


def _preview_command(command: list[str], outcome_file: Path) -> str:
    """Format a runnable shell command with `TINA_OUTCOME_PATH` prefixed."""
    outcome_env = f"{harness.OUTCOME_PATH_VAR}={shlex.quote(str(outcome_file))}"
    return f"{outcome_env} {shlex.join(command)}"


def _preview_prompt(config: Config, track: TrackConfig, item: WorkItem | None) -> dict[str, Any]:
    """Assemble the genuine prompt and render the genuine command.

    The workdir is a real one that outlives the process — a printed command
    naming a prompt file that was deleted on the way out would not be runnable,
    and being runnable is the point. It is the only thing a dry run writes, and
    it lands in the OS temp dir. Real runs keep their auto-cleaned
    `TemporaryDirectory`.
    """
    harness_config = config.harness_config()
    workdir = Path(tempfile.mkdtemp(prefix="tina-"))
    outcome_file = harness.outcome_path(workdir)
    text = prompt.build(config.track_dir(track), item, outcome_file)
    prompt_file = harness.write_prompt(text, workdir)
    command = harness_config.command.render(
        prompt_file, workdir, model=track.model, session_dir=harness.session_path(workdir)
    )

    output.would(f"Prompt assembled: {prompt_file} ({len(text)} chars)")
    output.would(f"Would run: {_preview_command(command, outcome_file)}")
    output.would("Would verify artifacts and record the outcome from the agent's outcome.json")

    return {
        "harness": harness_config.name,
        "command": command,
        "prompt_file": str(prompt_file),
        "prompt_chars": len(text),
    }


#: Effective statuses that trigger write-back: the runs a human must be told
#: about. A lying `resolved` arrives here as `needs_human` via verification.
WRITE_BACK_STATUSES = frozenset({OutcomeStatus.FAILED, OutcomeStatus.NEEDS_HUMAN})

#: Details longer than this are cut from the failure comment. The comment is
#: a pointer to the run, not a transcript of it.
_DETAILS_LIMIT = 1000


def _write_back(track: TrackConfig, source: Source, item: WorkItem, record: RunRecord) -> None:
    """Leave a trace of a bad run on the item, and stop the query matching it.

    Runs after the record is logged, so a write-back problem can never change
    the recorded outcome — and the adapters' `annotate` and `block` never
    raise (ADR-013). Clean outcomes write nothing; so does `on_failure =
    "leave"`, the default, since annotating writes to the tracker and no
    existing deployment asked for that.
    """
    if track.on_failure != "annotate" or record.effective_status not in WRITE_BACK_STATUSES:
        return
    source.annotate(item, _failure_comment(record))
    source.block(item)


def _failure_comment(record: RunRecord) -> str:
    """The effective status, the agent's details, and the log link.

    When the executor cannot name its logs the link line is simply absent —
    a comment must never say "logs unavailable" where a pointer belongs. The
    text names no runner: it is read by whoever owns the ticket, in a factory
    that has its own name, and "tina" would be a vendor leaking onto a
    surface that is not Tina's.
    """
    status = f"run ended {record.effective_status}"
    if record.report.verified is False:
        status += " (the agent reported resolved, but artifact verification failed)"
    lines = [f"Automated {status}; blocking this item from re-dispatch."]
    if record.report.details:
        details = record.report.details
        if len(details) > _DETAILS_LIMIT:
            details = details[:_DETAILS_LIMIT] + "…"
        lines.append(details)
    if record.run_url:
        lines.append(f"Run logs: {record.run_url}")
    return "\n\n".join(lines)


def _run_error(
    track: TrackConfig,
    source: Source,
    item: WorkItem,
    stage: Literal["agent", "verify"],
    exc: Exception,
    report: OutcomeReport | None,
    exit_code: int | None,
    started: float,
    run_url: str | None,
    post_run: PostRun | None = None,
) -> None:
    """Record a claimed run that Tina could not finish, then apply `on_failure`.

    The caller re-raises: this is a Tina failure and still exits nonzero, never
    an agent outcome. `stage` says where it stopped — running the agent, or
    verifying its report. A report the agent already wrote is logged as written;
    `verified` stays unset because verification reached no verdict.

    Under `on_failure = "annotate"` the item is annotated and blocked, as for a
    bad outcome, so it does not sit claimed and unexplained. Under `"leave"`
    the tracker is untouched. A write-back problem is logged and never replaces
    the original exception. `post_run` then gets a `failed` record that names
    the stage, whatever `on_failure` says.
    """
    logger.error(
        "run error",
        extra={
            "track": track.name,
            "item": item.id,
            "stage": stage,
            "error": f"{type(exc).__name__}: {exc}",
            "report": (
                report.model_copy(update={"verified": None}).model_dump(mode="json")
                if report is not None
                else None
            ),
            "exit_code": exit_code,
            "duration_seconds": round(time.monotonic() - started, 3),
            "run_url": run_url,
        },
    )
    if track.on_failure == "annotate":
        try:
            source.annotate(item, _error_comment(stage, run_url))
            source.block(item)
        except Exception as write_back:
            logger.warning("write-back failed", extra={"item": item.id, "error": str(write_back)})
    if post_run is None:
        return
    failed = RunRecord.build(
        track=track.name,
        item=item.id,
        report=OutcomeReport(
            outcome=OutcomeStatus.FAILED,
            details=f"run stopped with an error while {_stage_text(stage)}",
        ),
        exit_code=exit_code,
        duration_seconds=time.monotonic() - started,
        run_url=run_url,
    )
    _post_run(post_run, track, item, failed)


def _error_comment(stage: str, run_url: str | None) -> str:
    """Like `_failure_comment`, for a run that ended in an error rather than an
    outcome. The error and the agent's report stay in the logs."""
    lines = [
        f"Automated run stopped with an error while {_stage_text(stage)};"
        " blocking this item from re-dispatch."
    ]
    if run_url:
        lines.append(f"Run logs: {run_url}")
    return "\n\n".join(lines)


def _stage_text(stage: str) -> str:
    return "verifying the agent's report" if stage == "verify" else "running the agent"


def _record(
    track: str,
    item: str,
    report: OutcomeReport,
    exit_code: int | None,
    started: float,
    run_url: str | None = None,
) -> RunRecord:
    record = RunRecord.build(
        track=track,
        item=item,
        report=report,
        exit_code=exit_code,
        duration_seconds=time.monotonic() - started,
        run_url=run_url,
    )
    logger.info("run complete", extra=record.model_dump(mode="json"))
    return record


def main() -> None:
    """Console script and `python -m tina` entrypoint."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
