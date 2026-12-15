"""TOML configuration.

A config file declares which harness and executor to use, how to invoke each
harness, and one table per track::

    harness = "pi"
    executor = "local"
    tracks_dir = "tracks"

    [harnesses.pi]
    command = ["pi", "-p", "@{prompt_file}"]

    [vul]
    source = "jira"
    query = "project = VUL AND status = Open AND assignee IS EMPTY"
    track = "remediate"
    result = "github:pr"

Every table that is not `harnesses` or `executors` is a track, keyed by its
table name.

A track may name its query outright, or give the parts and let Tina build it
(`tina.query`): a Jira `project` plus `filters`, or a GitHub `repo` plus
`labels`. Onboarding a team is then one array edit. A Jira track that writes
its own `query` may still add `filters`, which narrow it.

Three environment variables override the top-level paths, so one image runs
against configs mounted anywhere: `TINA_TRACKS_DIR`, `TINA_ARTIFACTS_DIR`, and
— read by `tina.control`, not here — `TINA_CONTROL`. A program embedding Tina
passes the same three as keyword arguments to `load` instead, under whatever
names its own environment uses.
"""

from __future__ import annotations

import os
import re
import tomllib
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from tina import query as query_builders
from tina.errors import TinaError


class ExecutorKind(StrEnum):
    LOCAL = "local"
    CLOUDRUN = "cloudrun"
    SANDBOX = "sandbox"


class SandboxLifecycleMode(StrEnum):
    EPHEMERAL = "ephemeral"
    PERSISTENT = "persistent"
    FORK_PER_TASK = "fork-per-task"


SOURCES = ("jira", "github")
EXECUTORS = tuple(kind.value for kind in ExecutorKind)

#: The only substitutions a harness command line may reference.
PLACEHOLDERS = frozenset({"prompt_file", "outcome_dir", "model", "session_dir"})
# Hyphens are matched so that `{prompt-file}` is reported as the typo it is,
# rather than falling through to the vaguer "no {prompt_file}" complaint. JSON
# and shell brace expansions do not match: they contain quotes, colons, commas.
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_-]*)\}")

# Top-level scalars, as opposed to tables that define adapters or tracks.
_SCALAR_KEYS = frozenset(
    {"harness", "executor", "tracks_dir", "control", "artifacts_dir", "models"}
)
_ADAPTER_TABLES = frozenset({"harnesses", "executors", "sources"})

#: Environment overrides for the top-level paths. One image, many mounts.
TRACKS_DIR_VAR = "TINA_TRACKS_DIR"
ARTIFACTS_DIR_VAR = "TINA_ARTIFACTS_DIR"

#: The placeholder a Cloud Run `job` may carry, for one job per track.
TRACK_PLACEHOLDER = "{track}"

#: The namespace of environment variables tina itself owns (TINA_CONTROL,
#: TINA_HARNESS_TIMEOUT, ...). A track shadowing one would change tina's
#: behavior out from under the deployment, so the collision fails at load.
RESERVED_ENV_PREFIX = "TINA_"
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


#: Keys that configure the queue a sweep track does not have. Setting any of
#: them on a sweep entry — even to its default value — fails at load, named.
_QUEUE_ONLY_KEYS = frozenset(
    {
        "source",
        "query",
        "repo",
        "claim",
        "claim_label",
        "claim_transition",
        "handoff_label",
        "on_failure",
        "blocked_label",
        "blocked_transition",
        "max_concurrency",
        "project",
        "status",
        "filters",
        "extra",
        "labels",
        "options",
    }
)

#: Structured query inputs, by the source they build a query for. A key from
#: the other source's set is a config bug, named at load.
_JIRA_QUERY_KEYS = ("project", "status", "filters", "extra")
_GITHUB_QUERY_KEYS = ("labels",)
#: The structured inputs a full `query` replaces. `filters` is absent: it
#: narrows a full Jira query instead of building one.
_OVERRIDDEN_KEYS = ("project", "status", "extra", "labels")

# Values the query builders interpolate. Validated here so the builders can
# concatenate without escaping: a team name with a quote in it is at best a
# broken query, at worst an injected one.
_JIRA_PROJECT = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_JIRA_FIELD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _\-\[\]\.]*$")
_JIRA_VALUE = re.compile(r"^[A-Za-z0-9 _\-'&.:/]+$")
_GITHUB_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
# Quoted values (status, labels) refuse the quote, the backslash that escapes
# it, and control characters; spaces and other punctuation are legitimate.
_GITHUB_LABEL = re.compile(r'^[^"\\\s\x00-\x1f\x7f-\x9f][^"\\\x00-\x1f\x7f-\x9f]*$')
_JIRA_STATUS = _GITHUB_LABEL
_JIRA_LABEL = re.compile(r'^[^"\\\s\x00-\x1f\x7f-\x9f]+$')

_GITHUB_LABEL_RULE = (
    "may not contain quotes, backslashes, or control characters, or start with whitespace"
)
_JIRA_LABEL_RULE = "no whitespace, quotes, backslashes, or control characters"


class ConfigError(TinaError, ValueError):
    """Raised for anything wrong with a config file. Always names the file."""


class ArgvTemplate(BaseModel):
    """A harness command line with the run-specific paths still to fill in.

    Validated at config load, because both mistakes it catches are otherwise
    silent: a typo'd placeholder is passed to the agent verbatim as a literal
    argument, and a template with no `{prompt_file}` runs an agent that was
    never given the prompt.
    """

    args: list[str] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _accept_bare_list(cls, data: Any) -> Any:
        """`command = [...]` in TOML is the list itself, not a table."""
        return {"args": data} if isinstance(data, list) else data

    @model_validator(mode="after")
    def _check_placeholders(self) -> ArgvTemplate:
        used = {match.group(1) for arg in self.args for match in _PLACEHOLDER.finditer(arg)}
        unknown = sorted(used - PLACEHOLDERS)
        if unknown:
            known = ", ".join(f"{{{name}}}" for name in sorted(PLACEHOLDERS))
            named = ", ".join(f"{{{name}}}" for name in unknown)
            raise ValueError(f"unknown placeholder(s) {named}; only {known} are substituted")
        if "prompt_file" not in used:
            raise ValueError(
                "must reference {prompt_file} somewhere, or the agent never receives the prompt"
            )
        return self

    def uses(self, name: str) -> bool:
        """Whether any argument references the named placeholder."""
        return any(
            match.group(1) == name for arg in self.args for match in _PLACEHOLDER.finditer(arg)
        )

    def render(
        self,
        prompt_file: Path,
        outcome_dir: Path,
        model: str | None = None,
        session_dir: Path | None = None,
    ) -> list[str]:
        """Substitute the run-specific values. Everything else passes through."""
        substitutions = {"{prompt_file}": str(prompt_file), "{outcome_dir}": str(outcome_dir)}
        if model is not None:
            substitutions["{model}"] = model
        if session_dir is not None:
            substitutions["{session_dir}"] = str(session_dir)
        rendered = []
        for arg in self.args:
            for token, value in substitutions.items():
                arg = arg.replace(token, value)
            rendered.append(arg)
        return rendered


class HarnessRetry(BaseModel):
    """One class of harness failure worth re-running, and the waits to spend.

    A model provider that sheds load exits the harness nonzero for a condition
    that clears on its own. The rule names the output text that identifies
    the condition and a ladder of waits — one retry per entry — so the run
    survives the blip instead of failing the item. Rules are tried in the
    order configured: put the most specific first, since a quota line often
    also carries the words a capacity line does.
    """

    model_config = ConfigDict(extra="forbid")

    markers: list[str] = Field(min_length=1)
    # Each wait goes to time.sleep: a negative, NaN, or infinite one would only
    # fail (or hang) after the marker matched, so it is rejected at load.
    waits: list[Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]] = Field(
        min_length=1
    )
    reason: str = ""

    def matches(self, text: str) -> bool:
        return any(marker in text for marker in self.markers)


class HarnessConfig(BaseModel):
    """How to invoke one agent harness."""

    model_config = ConfigDict(extra="forbid")

    name: str
    command: ArgvTemplate
    # Output markers that mean "run it again", with the waits between tries.
    # Empty means a nonzero exit is final. When any rule is set, the harness's
    # output is relayed line by line so the markers can be seen — it still
    # reaches the log, just not through Tina's stdout (which is JSON).
    retry: list[HarnessRetry] = Field(default_factory=list)


class CloudRunOptions(BaseModel):
    """`[executors.cloudrun]`. Which job the dispatcher creates executions of."""

    model_config = ConfigDict(extra="forbid")

    project: str = Field(min_length=1)
    region: str = Field(min_length=1)
    # May carry `{track}` for one job per track — how a deployment gives each
    # track its own machine size and timeout without Tina knowing either.
    job: str = Field(min_length=1)
    in_flight_window: int = Field(default=86400, gt=0, strict=True)
    jobs: dict[str, Annotated[str, Field(min_length=1)]] = Field(default_factory=dict)
    timeouts: dict[str, Annotated[int, Field(gt=0, strict=True)]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _timeouts_fit_the_window(self) -> CloudRunOptions:
        over = sorted(
            name for name, seconds in self.timeouts.items() if seconds > self.in_flight_window
        )
        if over:
            raise ValueError(
                f"timeouts for {', '.join(over)} exceed in_flight_window"
                f" ({self.in_flight_window}s); live workers would go uncounted"
            )
        return self

    def job_name(self, track: str) -> str:
        return self.jobs.get(track, self.job).replace(TRACK_PLACEHOLDER, track)

    def timeout(self, track: str) -> timedelta | None:
        seconds = self.timeouts.get(track)
        return None if seconds is None else timedelta(seconds=seconds)

    def job_path(self, track: str = "") -> str:
        return f"projects/{self.project}/locations/{self.region}/jobs/{self.job_name(track)}"


class SourceCommand(BaseModel):
    """`[sources.<name>]`: a connector process (ADR-019, docs/connector-protocol.md).

    Names the program Tina launches to reach a tracker, the way `[harnesses.*]`
    names the harness. A track whose `source` names one of these gets a
    connector client instead of an in-process adapter.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    command: list[str] = Field(min_length=1)
    timeout: float = Field(default=120.0, gt=0)


RESERVED_PROXY_ENV_NAMES = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "FTP_PROXY",
        "SOCKS_PROXY",
        "NO_PROXY",
        "GRPC_PROXY_EXP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "CURL_CA_BUNDLE",
        "GIT_SSL_CAINFO",
        "GIT_SSL_CAPATH",
        "NODE_TLS_REJECT_UNAUTHORIZED",
        "GIT_SSL_NO_VERIFY",
        "PYTHONHTTPSVERIFY",
        "CURL_INSECURE",
    }
)
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_TEMPLATE_BRACE = re.compile(r"\{([^}]*)\}")


def _default_env_allowlist() -> list[str]:
    return ["PATH", "HOME", "LANG", "LC_ALL", "TERM", "TZ"]


def _default_env_denylist() -> list[str]:
    return [
        "*_TOKEN",
        "*_SECRET",
        "*_KEY",
        "*_APIKEY*",
        "*_API_KEY*",
        "*_PASSWORD",
        "*_PASSWD",
        "*_CREDENTIAL*",
        "*_AUTH*",
        "*_PAT",
        "*_PRIVATE*",
        "JIRA_*",
        "GITHUB_*",
        "GH_*",
        "AWS_*",
        "AZURE_*",
        "GCP_*",
        "GOOGLE_*",
        "CLOUDSDK_*",
        "ANTHROPIC_*",
        "OPENAI_*",
        "GEMINI_*",
        "VERTEX_*",
        "KUBECONFIG",
        "SSH_AUTH_SOCK",
        "TINA_CONTROL*",
    ]


class EgressProxyOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(min_length=1)
    ca_bundle: str | None = Field(default=None, min_length=1)
    no_proxy: list[str] = Field(default_factory=list)
    token_command: list[Annotated[str, Field(min_length=1)]] | None = Field(
        default=None, min_length=1
    )
    token_env: str = "EGRESS_PROXY_TOKEN"
    env_allowlist: list[str] = Field(default_factory=_default_env_allowlist)
    env_denylist: list[str] = Field(default_factory=_default_env_denylist)

    @field_validator("endpoint")
    @classmethod
    def _check_endpoint(cls, value: str) -> str:
        if _CONTROL_OR_SPACE.search(value):
            raise ValueError("endpoint must not contain whitespace or control characters")
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("endpoint must be an http:// or https:// URL with a hostname")
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(f"endpoint has invalid port: {exc}") from None
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("endpoint must not embed credentials; use token_command instead")
        return value

    @field_validator("ca_bundle")
    @classmethod
    def _check_ca_bundle(cls, value: str | None) -> str | None:
        if value is not None and _CONTROL_CHARS.search(value):
            raise ValueError("ca_bundle must not contain control characters")
        return value

    @field_validator("no_proxy")
    @classmethod
    def _check_no_proxy(cls, value: list[str]) -> list[str]:
        for entry in value:
            if not entry or "," in entry or _CONTROL_OR_SPACE.search(entry):
                raise ValueError(
                    f"no_proxy entry {entry!r} must be non-empty without commas or whitespace"
                )
        return value

    @field_validator("token_env")
    @classmethod
    def _check_token_env(cls, value: str) -> str:
        if not _ENV_NAME.fullmatch(value):
            raise ValueError(
                f"token_env {value!r} must be uppercase letters, digits, and underscores"
            )
        if value.startswith(RESERVED_ENV_PREFIX):
            raise ValueError(
                f"token_env {value!r} collides with tina's own {RESERVED_ENV_PREFIX}* variables"
            )
        if value in RESERVED_PROXY_ENV_NAMES:
            raise ValueError(f"token_env {value!r} collides with a proxy or TLS environment name")
        return value

    @field_validator("env_allowlist")
    @classmethod
    def _check_env_allowlist(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _ENV_NAME.fullmatch(name):
                raise ValueError(
                    f"env_allowlist entry {name!r} must be an exact uppercase env name"
                )
        return value

    @field_validator("env_denylist")
    @classmethod
    def _check_env_denylist(cls, value: list[str]) -> list[str]:
        for pattern in value:
            if not pattern or _CONTROL_OR_SPACE.search(pattern):
                raise ValueError(
                    f"env_denylist entry {pattern!r} must be non-empty without whitespace"
                )
        return value


class SandboxOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    driver: str = Field(default="local", min_length=1)
    lifecycle: SandboxLifecycleMode = SandboxLifecycleMode.FORK_PER_TASK
    checkpoint: str | None = Field(default=None, min_length=1)
    checkpoints: dict[str, Annotated[str, Field(min_length=1)]] = Field(default_factory=dict)
    idle_pause_seconds: int | None = Field(default=None, gt=0, strict=True)
    ttl_seconds: int | None = Field(default=None, gt=0, strict=True)
    timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    timeouts: dict[str, Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]] = Field(
        default_factory=dict
    )
    run_url_template: str | None = Field(default=None, min_length=1)
    worker_command: list[Annotated[str, Field(min_length=1)]] | None = Field(
        default=None, min_length=1
    )
    worker_config_path: str | None = Field(default=None, min_length=1)
    egress_proxy: EgressProxyOptions | None = None
    driver_options: dict[str, Any] = Field(default_factory=dict)

    @field_validator("run_url_template")
    @classmethod
    def _check_run_url_template(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _CONTROL_OR_SPACE.search(value):
            raise ValueError("run_url_template must not contain whitespace or control characters")
        placeholders = {match.group(1) for match in _TEMPLATE_BRACE.finditer(value)}
        unknown = sorted(placeholders - {"sandbox_id"})
        if unknown:
            raise ValueError(
                f"run_url_template only substitutes {{sandbox_id}}; found {', '.join(unknown)}"
            )
        rendered = value.replace("{sandbox_id}", "sandbox")
        if "{" in rendered or "}" in rendered:
            raise ValueError("run_url_template contains unmatched braces")
        parsed = urlsplit(rendered)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("run_url_template must be an http:// or https:// URL with a hostname")
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(f"run_url_template has invalid port: {exc}") from None
        return value

    @model_validator(mode="after")
    def _check_lifecycle_and_timers(self) -> SandboxOptions:
        if (
            self.ttl_seconds is not None
            and self.idle_pause_seconds is not None
            and self.ttl_seconds < self.idle_pause_seconds
        ):
            raise ValueError("ttl_seconds must be greater than or equal to idle_pause_seconds")
        if (
            self.lifecycle is SandboxLifecycleMode.FORK_PER_TASK
            and self.checkpoint is None
            and not self.checkpoints
        ):
            raise ValueError('lifecycle = "fork-per-task" requires checkpoint or checkpoints')
        return self

    def checkpoint_for(self, track: str) -> str | None:
        return self.checkpoints.get(track, self.checkpoint)

    def timeout_for(self, track: str) -> float | None:
        return self.timeouts.get(track, self.timeout_seconds)


class ExecutorOptions(BaseModel):
    """The `[executors.*]` tables. `local` takes none, so it has no entry."""

    model_config = ConfigDict(extra="forbid")

    cloudrun: CloudRunOptions | None = None
    sandbox: SandboxOptions | None = None


class TrackConfig(BaseModel):
    """One `source -> skill -> result` pipeline."""

    model_config = ConfigDict(extra="forbid")

    name: str
    # How the track gets work: "queue" runs the source query and hands each
    # worker one item; "sweep" launches one worker with no item, and the skill
    # discovers, dedupes, and delivers the work itself.
    mode: Literal["queue", "sweep"] = "queue"
    # Required for queue tracks; a sweep has neither, enforced in _check_mode.
    # A built-in adapter name, or the name of a `[sources.<name>]` connector.
    source: str | None = None
    # The full tracker query. Given outright, or built from the structured
    # inputs below (`tina.query`) when absent — never both. On a Jira track,
    # `filters` narrows a full query instead (`tina.query.jira_scope`).
    query: str = ""
    track: str
    # Jira structured inputs: the project searched, the status an item must be
    # in (the tracker's queued status, "Open" unless the workflow names it
    # otherwise), one `"Field" in (...)` clause per filters entry, and an
    # extra predicate appended as `AND (...)`.
    project: str | None = None
    status: str | None = Field(default=None, min_length=1)
    filters: dict[str, list[str]] = Field(default_factory=dict)
    extra: str | None = Field(default=None, min_length=1)
    # GitHub structured input: labels an issue must carry, all of them. The
    # repo is `repo`, required for the source anyway.
    labels: list[str] = Field(default_factory=list)
    # `[<track>.options]`: opaque to Tina, handed to a connector process at
    # `initialize`, which validates it (ADR-019). Invalid on a built-in source.
    options: dict[str, Any] = Field(default_factory=dict)
    # A track is on by virtue of being present; false ships it without running
    # it. Disabled tracks are still fully validated so they cannot rot.
    enabled: bool = True
    # The model the harness runs for this track, substituted for {model} in the
    # command. Required exactly when the selected harness references {model} —
    # both mismatch directions fail at load, in _validate_model. Whether the
    # model exists in the provider stays the deployment's problem.
    model: str | None = None
    # A declaration only: the agent produces the result with its own tools.
    result: str | None = None
    # GitHub Issues needs to know which repo the query and claims apply to.
    repo: str | None = None
    # The exclusion marker `block()` applies — a label on both trackers. The
    # track query has to exclude it, or blocked items match again (ADR-013).
    blocked_label: str = Field(default="tina-blocked", min_length=1)
    # Jira only: `block()` transitions to this status instead of labeling. A
    # status the query's own `status =` clause already excludes, so the query
    # needs no label guard — and humans see the item where they expect it.
    blocked_transition: str | None = Field(default=None, min_length=1)
    # This track's own cap on live workers. A track that declares one is not
    # bounded by the control file's `max_concurrency` — it opted out of the
    # fleet knob — but `paused` still stops it like any other.
    max_concurrency: int | None = Field(default=None, gt=0, strict=True)
    # What a bad run leaves on the item: "leave" retries it next cycle;
    # "annotate" comments the effective status and applies `blocked_label`.
    on_failure: Literal["leave", "annotate"] = "leave"
    # How the worker claims (ADR-014): "assign" the bot, apply `claim_label`,
    # or "none" — no claim, dedupe is the query's job.
    claim: Literal["assign", "none", "label"] = "assign"
    claim_label: str | None = None
    # A Jira transition applied after a successful claim, so the queued status
    # stays truthful and humans can requeue by transition.
    claim_transition: str | None = None
    # Jira only: a label that hands one ticket to this track whatever its
    # query says (ADR-020). Tina ORs a branch selecting it onto the query, and
    # the claim consumes it. Unset means the track takes no handoffs.
    handoff_label: str | None = None
    # Literal strings merged over the inherited environment for the harness
    # subprocess only — how a track skill's scripts get configured.
    env: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_mode(self) -> TrackConfig:
        if self.mode == "sweep":
            stray = sorted(set(_QUEUE_ONLY_KEYS) & self.model_fields_set)
            if stray:
                raise ValueError(f'mode = "sweep" has no queue; remove: {", ".join(stray)}')
            return self
        if self.source is None:
            raise ValueError('mode = "queue" requires source')
        return self

    @field_validator("project")
    @classmethod
    def _check_project(cls, value: str | None) -> str | None:
        if value is not None and not _JIRA_PROJECT.fullmatch(value):
            raise ValueError(f"project {value!r} must be a Jira project key (letters, digits, _)")
        return value

    @field_validator("status")
    @classmethod
    def _check_status(cls, value: str | None) -> str | None:
        if value is not None and not _JIRA_STATUS.fullmatch(value):
            raise ValueError(
                f"status {value!r} may not contain quotes, backslashes, or control characters,"
                " or start with whitespace"
            )
        return value

    @field_validator("filters")
    @classmethod
    def _check_filters(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for field, values in value.items():
            if not _JIRA_FIELD.fullmatch(field):
                raise ValueError(f"filter field {field!r} contains characters JQL cannot quote")
            if not values:
                raise ValueError(f"filter {field!r} must list at least one value")
            for item in values:
                if not _JIRA_VALUE.fullmatch(item):
                    raise ValueError(
                        f"filter value {item!r} for {field!r} may only contain letters, digits,"
                        " spaces, and - _ ' & . : /"
                    )
        return value

    @field_validator("repo")
    @classmethod
    def _check_repo(cls, value: str | None) -> str | None:
        if value is not None and not _GITHUB_REPO.fullmatch(value):
            raise ValueError(f'repo {value!r} must be "owner/name"')
        return value

    @field_validator("labels")
    @classmethod
    def _check_labels(cls, value: list[str]) -> list[str]:
        for label in value:
            if not _GITHUB_LABEL.fullmatch(label):
                raise ValueError(f"label {label!r} {_GITHUB_LABEL_RULE}")
        return value

    @model_validator(mode="after")
    def _check_claim_policy(self) -> TrackConfig:
        if self.claim == "label" and not self.claim_label:
            raise ValueError('claim = "label" requires claim_label')
        if self.claim != "label" and self.claim_label is not None:
            raise ValueError('claim_label only applies with claim = "label"')
        if self.handoff_label is not None:
            taken = {"claim_label": self.claim_label, "blocked_label": self.blocked_label}
            clash = sorted(key for key, label in taken.items() if label == self.handoff_label)
            if clash:
                raise ValueError(f"handoff_label must differ from {', '.join(clash)}")
        if self.claim_transition is not None and self.claim == "none":
            raise ValueError(
                'claim_transition cannot apply under claim = "none" — nothing is ever claimed'
            )
        return self

    @field_validator("handoff_label")
    @classmethod
    def _check_handoff_label(cls, value: str | None) -> str | None:
        if value is not None and not _JIRA_LABEL.fullmatch(value):
            raise ValueError(f"handoff_label {value!r} must be one Jira label: {_JIRA_LABEL_RULE}")
        return value

    @field_validator("env")
    @classmethod
    def _check_env_names(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not _ENV_NAME.fullmatch(name):
                raise ValueError(
                    f"env name {name!r} must be uppercase letters, digits, and"
                    " underscores, starting with a letter"
                )
            if name.startswith(RESERVED_ENV_PREFIX):
                raise ValueError(
                    f"env name {name!r} collides with tina's own {RESERVED_ENV_PREFIX}* variables"
                )
        return value

    @field_validator("model")
    @classmethod
    def _check_model_shape(cls, value: str | None) -> str | None:
        if value is not None and (not value or any(c.isspace() for c in value)):
            raise ValueError("model must be non-empty and contain no whitespace")
        return value


class Config(BaseModel):
    """A parsed config file."""

    path: Path
    harness: str
    executor: str = "local"
    # The models the harness may run, as the exact strings `{model}` takes.
    # Empty means unconstrained. When set, every track's `model` and every
    # `run --model` override must be one of them: a model the provider does
    # not serve this deployment fails every run of the track that names it,
    # from inside the harness where nobody is looking. The list is the one
    # place that says which models this deployment has enabled — and what a
    # live probe (`doctor`) has to prove answers.
    models: list[str] = Field(default_factory=list)
    tracks_dir: Path = Path("tracks")
    # Where the control file lives, when the deployment does not use
    # TINA_CONTROL. None means no control plane configured here.
    control: Path | None = None
    # Where each run's session directory gets copied after the harness exits.
    # None skips the copy; {session_dir} still substitutes either way.
    artifacts_dir: Path | None = None
    # The explicit overrides `load` received, as the variables a worker reads
    # them back from. Executors forward these, so the worker they spawn
    # resolves the same tracks and artifacts as the dispatcher. The control
    # file is dispatcher-only and never forwarded.
    worker_env: dict[str, str] = Field(default_factory=dict)
    harnesses: dict[str, HarnessConfig] = Field(default_factory=dict)
    executors: ExecutorOptions = Field(default_factory=ExecutorOptions)
    sources: dict[str, SourceCommand] = Field(default_factory=dict)
    tracks: dict[str, TrackConfig] = Field(default_factory=dict)

    def connector(self, track: TrackConfig) -> SourceCommand | None:
        """The connector process a track's source names, if it names one."""
        return self.sources.get(track.source or "")

    def harness_config(self) -> HarnessConfig:
        return self.harnesses[self.harness]

    @field_validator("models")
    @classmethod
    def _check_models(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for model in value:
            if not model or any(c.isspace() for c in model):
                raise ValueError(f"model {model!r} must be non-empty and contain no whitespace")
            if model in seen:
                raise ValueError(f"model {model!r} is listed twice")
            seen.add(model)
        return value

    def allows_model(self, model: str) -> bool:
        """Whether `model` may run here: listed, or nothing is listed."""
        return not self.models or model in self.models

    def track(self, name: str) -> TrackConfig:
        """The track table named, matched case-insensitively.

        Schedulers and IaC tend to upper-case names on their way through an
        environment variable; the table key is still the canonical spelling.
        """
        if name in self.tracks:
            return self.tracks[name]
        lowered = name.lower()
        for key, track in self.tracks.items():
            if key.lower() == lowered:
                return track
        known = ", ".join(sorted(self.tracks)) or "none"
        raise ConfigError(f"{self.path}: no track named {name!r} (defined: {known})")

    def cloudrun_options(self) -> CloudRunOptions:
        if self.executors.cloudrun is None:
            raise ConfigError(
                f"{self.path}: executor 'cloudrun' requires an [executors.cloudrun] table",
                fix="Add an [executors.cloudrun] table with project, region, and job keys.",
            )
        return self.executors.cloudrun

    def sandbox_options(self) -> SandboxOptions:
        if self.executors.sandbox is None:
            raise ConfigError(
                f"{self.path}: executor 'sandbox' requires an [executors.sandbox] table",
                fix="Add an [executors.sandbox] table with driver and lifecycle options.",
            )
        return self.executors.sandbox

    def track_dir(self, track: TrackConfig) -> Path:
        """Absolute path of the track's skill, resolved against the config file."""
        base = self.tracks_dir
        if not base.is_absolute():
            base = self.path.parent / base
        return base / track.track

    def control_path(self) -> Path | None:
        """Absolute path of the control file, resolved against the config file."""
        if self.control is None or self.control.is_absolute():
            return self.control
        return self.path.parent / self.control

    def artifacts_path(self) -> Path | None:
        """Absolute path of the artifacts directory, resolved against the config file."""
        if self.artifacts_dir is None or self.artifacts_dir.is_absolute():
            return self.artifacts_dir
        return self.path.parent / self.artifacts_dir


def load(
    path: Path | str,
    *,
    tracks_dir: Path | str | None = None,
    control: Path | str | None = None,
    artifacts_dir: Path | str | None = None,
) -> Config:
    """Read and validate a config file. Fails fast with the file name in the message.

    The keyword overrides are the library caller's equivalent of the
    `TINA_*` environment variables the CLI honors: a program embedding Tina
    decides where its tracks, control file, and artifacts live under its own
    names, and passes the paths here. An override wins over both the file and
    the environment.
    """
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path}: config file not found") from None
    except tomllib.TOMLDecodeError as exc:
        fix = ""
        if "overwrite" in str(exc):
            # The common one: `harness = "pi"` followed by `[harness.pi]`. TOML
            # forbids reusing a scalar key as a table, so definitions live under
            # the plural `[harnesses.*]` / `[executors.*]`.
            fix = (
                "harness/executor select an adapter by name; define them under"
                " [harnesses.<name>] and [executors.<name>]"
            )
        raise ConfigError(f"{path}: invalid TOML: {exc}", fix=fix) from None
    return parse(raw, path, tracks_dir=tracks_dir, control=control, artifacts_dir=artifacts_dir)


def parse(
    raw: dict[str, Any],
    path: Path | str = "<config>",
    *,
    tracks_dir: Path | str | None = None,
    control: Path | str | None = None,
    artifacts_dir: Path | str | None = None,
) -> Config:
    """Build a Config from an already-decoded TOML mapping. Overrides as in `load`."""
    path = Path(path)

    if "harness" not in raw:
        raise ConfigError(f"{path}: missing required top-level key 'harness'")

    harnesses = {
        name: _build(HarnessConfig, {"name": name, **table}, path, f"[harnesses.{name}]")
        for name, table in _tables(raw.get("harnesses", {}), path, "harnesses")
    }
    connectors = {
        name: _build(SourceCommand, {"name": name, **table}, path, f"[sources.{name}]")
        for name, table in _tables(raw.get("sources", {}), path, "sources")
    }

    tracks = {}
    for name, table in raw.items():
        if name in _SCALAR_KEYS or name in _ADAPTER_TABLES:
            continue
        if not isinstance(table, dict):
            raise ConfigError(
                f"{path}: unexpected top-level key {name!r}; expected one of "
                f"{', '.join(sorted(_SCALAR_KEYS))} or a track table"
            )
        # The table key is the track's identity: dispatch enqueues it and the
        # worker looks it up by it. A `name` that differs would split the two.
        if table.get("name", name) != name:
            raise ConfigError(
                f"{path}: [{name}]: name {table['name']!r} conflicts with the table key;"
                " a track is named by its table"
            )
        track = _build(
            TrackConfig,
            {"track": name, **table, "name": name},
            path,
            f"[{name}]",
        )
        _check_source_keys(track, {str(key) for key in table}, connectors, path)
        structured = sorted(set(_OVERRIDDEN_KEYS) & set(table))
        if table.get("query") and structured:
            raise ConfigError(
                f"{path}: [{name}]: query is a full override; remove it or the structured"
                f" inputs ({', '.join(structured)})"
            )
        tracks[name] = (
            track
            if track.source in connectors or track.source not in SOURCES
            else _with_query(track)
        )

    config = _build(
        Config,
        {
            "path": path,
            "harness": raw["harness"],
            "executor": raw.get("executor", "local"),
            "tracks_dir": tracks_dir
            or os.environ.get(TRACKS_DIR_VAR)
            or raw.get("tracks_dir", "tracks"),
            "control": control or raw.get("control"),
            "artifacts_dir": artifacts_dir
            or os.environ.get(ARTIFACTS_DIR_VAR)
            or raw.get("artifacts_dir"),
            "worker_env": {
                var: str(value)
                for var, value in ((TRACKS_DIR_VAR, tracks_dir), (ARTIFACTS_DIR_VAR, artifacts_dir))
                if value
            },
            "models": raw.get("models", []),
            "harnesses": harnesses,
            "executors": dict(_tables(raw.get("executors", {}), path, "executors")),
            "sources": connectors,
            "tracks": tracks,
        },
        path,
        "config",
    )
    _validate_names(config)
    _validate_executor_tracks(config)
    _validate_model(config)
    _validate_handoffs(config)
    return config


#: Keys that configure a built-in adapter. On a connector track they belong
#: under [<track>.options] instead, in the connector's own vocabulary.
_BUILT_IN_KEYS = (
    *_JIRA_QUERY_KEYS,
    *_GITHUB_QUERY_KEYS,
    "repo",
    "claim_transition",
    "blocked_transition",
    "handoff_label",
)


def _check_source_keys(
    track: TrackConfig, given: set[str], connectors: dict[str, SourceCommand], path: Path
) -> None:
    """Which keys a track may carry depends on what its source is.

    A `[sources.<name>]` table makes the source a connector process — even
    when the name is one of the built-in adapters, which is how Tina's own
    connectors go through the same door (ADR-019). Then the built-in keys are
    refused and `options` is the connector's. Without such a table the source
    is the built-in adapter, `options` is meaningless, and the per-source key
    rules apply.
    """
    if track.mode == "sweep" or track.source is None:
        return
    where = f"{path}: [{track.name}]"
    if track.source in connectors:
        stray = sorted(set(_BUILT_IN_KEYS) & given)
        if stray:
            raise ConfigError(
                f"{where}: {', '.join(stray)} are built-in source keys; a connector takes its"
                f" keys under [{track.name}.options]"
            )
        return
    if track.source not in SOURCES:
        return  # _validate_names names the unknown source
    if "options" in given:
        raise ConfigError(
            f"{where}: options only applies to a connector; source {track.source!r} is built in",
            fix=f"Add a [sources.{track.source}] table with a command, or move the keys up.",
        )
    for key in ("blocked_label", "claim_label"):
        label = getattr(track, key)
        if label is None:
            continue
        if track.source == "jira" and not _JIRA_LABEL.fullmatch(label):
            raise ConfigError(
                f"{where}: {key} {label!r} must be one Jira label: {_JIRA_LABEL_RULE}"
            )
        if track.source == "github" and not _GITHUB_LABEL.fullmatch(label):
            raise ConfigError(f"{where}: {key} {label!r} {_GITHUB_LABEL_RULE}")
    if track.source == "jira":
        stray = sorted(set(_GITHUB_QUERY_KEYS) & given)
        if stray:
            raise ConfigError(f'{where}: {", ".join(stray)} only apply when source = "github"')
        if not track.query and track.project is None:
            raise ConfigError(f'{where}: source = "jira" requires query or project')
    else:
        stray = sorted(set(_JIRA_QUERY_KEYS) & given)
        if stray:
            raise ConfigError(f'{where}: {", ".join(stray)} only apply when source = "jira"')
        if track.handoff_label is not None:
            raise ConfigError(f"{where}: handoff_label only applies to jira tracks")
        if track.claim_transition is not None:
            raise ConfigError(f"{where}: claim_transition only applies to jira tracks")
        if track.blocked_transition is not None:
            raise ConfigError(f"{where}: blocked_transition only applies to jira tracks")


def _with_query(track: TrackConfig) -> TrackConfig:
    """Fill in the query a track gave the parts of, or narrow a full Jira
    query by its filters, then OR on the handoff branch when the track sets a
    handoff label. A sweep or an unfiltered override with no handoff passes
    through untouched."""
    if track.mode == "sweep":
        return track
    built = _built_query(track)
    if track.handoff_label:
        built = query_builders.jira_handoff(built, track.handoff_label, track.project)
    if built == track.query:
        return track
    return track.model_copy(update={"query": built})


def _built_query(track: TrackConfig) -> str:
    if track.query:
        if not track.filters:
            return track.query
        return query_builders.jira_scope(track.query, track.filters)
    if track.source == "jira":
        return query_builders.jira_query(
            str(track.project),
            track.status,
            track.filters,
            track.extra,
            claim_policy=track.claim,
            claim_label=track.claim_label,
            claim_transition=track.claim_transition,
            blocked_label=None if track.blocked_transition else track.blocked_label,
        )
    return query_builders.github_query(
        str(track.repo),
        track.labels,
        claim_label=track.claim_label if track.claim == "label" else None,
        blocked_label=track.blocked_label,
    )


def _tables(value: Any, path: Path, key: str) -> list[tuple[str, dict[str, Any]]]:
    if not isinstance(value, dict):
        raise ConfigError(f"{path}: [{key}] must be a table of named tables")
    tables: list[tuple[str, dict[str, Any]]] = []
    for name, table in value.items():
        if not isinstance(table, dict):
            raise ConfigError(f"{path}: [{key}.{name}] must be a table")
        tables.append((str(name), table))
    return tables


def _build[M: BaseModel](model: type[M], data: dict[str, Any], path: Path, where: str) -> M:
    try:
        return model(**data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or where}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"{path}: {where}: {problems}") from None


def _validate_names(config: Config) -> None:
    """Unknown adapter names are a config bug, not a runtime surprise."""
    if config.harness not in config.harnesses:
        known = ", ".join(sorted(config.harnesses)) or "none"
        raise ConfigError(
            f"{config.path}: harness {config.harness!r} has no [harnesses.{config.harness}] "
            f"table (defined: {known})"
        )
    if config.executor not in EXECUTORS:
        raise ConfigError(
            f"{config.path}: unknown executor {config.executor!r} "
            f"(supported: {', '.join(EXECUTORS)})"
        )
    for track in config.tracks.values():
        if (
            track.source is not None
            and track.source not in SOURCES
            and track.source not in config.sources
        ):
            known = ", ".join(sorted({*SOURCES, *config.sources})) or "none"
            raise ConfigError(
                f"{config.path}: [{track.name}]: unknown source {track.source!r} (known: {known})",
                fix="Name a built-in source, or add a [sources.<name>] table with its command.",
            )
        if track.source == "github" and track.source not in config.sources and not track.repo:
            raise ConfigError(
                f"{config.path}: [{track.name}]: source 'github' requires repo = \"owner/name\""
            )


def _validate_executor_tracks(config: Config) -> None:
    """A job or timeout for a track that does not exist is a typo, not a no-op."""
    cloudrun = config.executors.cloudrun
    if cloudrun is not None:
        for key, entries in (("jobs", cloudrun.jobs), ("timeouts", cloudrun.timeouts)):
            unknown = sorted(set(entries) - set(config.tracks))
            if unknown:
                raise ConfigError(
                    f"{config.path}: [executors.cloudrun]: {key} names unknown track(s)"
                    f" {', '.join(unknown)} (defined: {', '.join(sorted(config.tracks)) or 'none'})"
                )
    sandbox = config.executors.sandbox
    if sandbox is not None:
        for key, entries in (("checkpoints", sandbox.checkpoints), ("timeouts", sandbox.timeouts)):
            unknown = sorted(set(entries) - set(config.tracks))
            if unknown:
                raise ConfigError(
                    f"{config.path}: [executors.sandbox]: {key} names unknown track(s)"
                    f" {', '.join(unknown)} (defined: {', '.join(sorted(config.tracks)) or 'none'})"
                )
        if (
            sandbox.lifecycle is SandboxLifecycleMode.FORK_PER_TASK
            and sandbox.checkpoint is None
            and config.tracks
        ):
            missing = sorted(set(config.tracks) - set(sandbox.checkpoints))
            if missing:
                raise ConfigError(
                    f"{config.path}: [executors.sandbox]: lifecycle 'fork-per-task' has no"
                    f" checkpoint for track(s) {', '.join(missing)}",
                    fix="Set a default checkpoint or add every track to checkpoints.",
                )


def _validate_handoffs(config: Config) -> None:
    """One handoff label, one track: a label two tracks select would hand the
    same ticket to both."""
    owners: dict[str, str] = {}
    for track in config.tracks.values():
        label = track.handoff_label
        if label is None:
            continue
        if label in owners:
            raise ConfigError(
                f"{config.path}: [{track.name}]: handoff_label {label!r} is already"
                f" [{owners[label]}]'s",
                fix="Give each track its own handoff label.",
            )
        owners[label] = track.name


def _validate_model(config: Config) -> None:
    """Both mismatch directions between {model} and the track key fail at load,
    and so does a model the deployment has not listed.

    A command referencing {model} with no track value would run the agent with
    the literal `{model}` as an argument; a track value under a command that
    never references it would silently not reach the harness; a track naming
    a model outside `models` would fail every run at minute one of the
    harness, with the error surfacing where nobody is looking.
    """
    uses_model = config.harness_config().command.uses("model")
    for track in config.tracks.values():
        if uses_model and track.model is None:
            raise ConfigError(
                f"{config.path}: [{track.name}]: harness {config.harness!r} references"
                " {model} but the track sets no model"
            )
        if not uses_model and track.model is not None:
            raise ConfigError(
                f"{config.path}: [{track.name}]: model is set but harness"
                f" {config.harness!r} never references {{model}}"
            )
        if track.model is not None and not config.allows_model(track.model):
            raise ConfigError(
                f"{config.path}: [{track.name}]: model {track.model!r} is not in `models`"
                f" (listed: {', '.join(config.models)})",
                fix="Add it to the top-level `models` list once the provider serves it here.",
            )
