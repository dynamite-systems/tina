# Tina Architecture

---

## 1. What it is

An autonomus factory takes in pre-defined work items and produces work items that are relatively easily verified by a person and potentially with the right criteria, an agent.

Tina is an agent harness with guardrails. The factory does orchestration only.
The agent does all the performance, using its own tools.

---

## 2. Pieces

**Factory** — a Python package that selects a work item and calls an agent with a
single one-shot prompt containing that work item. Orchestration only.

**Agent harness** — invoked by the factory as a subprocess. Reference
implementation is pi, chosen because it has the smallest feature set. Claude
Code, Gemini CLI, and others are supported through the same adapter contract.

---

## 3. Entrypoints

Tina is a library with a CLI in front of it. Two data-plane subcommands:

```
tina dispatch --track vul               # what the scheduler calls
tina dispatch --track vul --track bug   # several tracks, one call per cadence
tina run --track vul --item VUL-123     # what the executor spawns; also local dev
```

and four control-plane ones ([ADR-011](adr/011-control-plane-data-plane-split.md)):

```
tina status --track vul                 # introspection: queued and in flight
tina tracks [--format json]             # introspection: what is configured
tina config-options [--format markdown] # introspection: every track key, from the schema
tina validate                           # admission: config and every skill, statically
tina doctor                             # admission: credentials, queries, harness, models, executor
```

Every subcommand splits its output by audience: stdout carries the structured
JSON log — one object per line, including the error record when a run fails —
and stderr carries the human-readable `✗ message / Cause: / Fix:` block, so a
collector parsing stdout never has prose to skip. `tracks` and
`config-options` are the exception: their whole output is data, on stdout, so
infrastructure and docs can be derived from it.

`--config` defaults to `$TINA_CONFIG`, then `tina.toml` in the working
directory. `TINA_TRACKS_DIR` and `TINA_ARTIFACTS_DIR` override the config's
paths the same way `TINA_CONTROL` does, so one image runs against a config
mounted anywhere. `run --model` runs one execution on a model other than the
track's own, for trying one out without editing the config.

### Embedding

Tina is a library first. A factory with its own operator CLI calls
`config.load(path, tracks_dir=…, control=…, artifacts_dir=…)`,
`cli.run_item`, `cli.dispatch_track` (with a `Governor`, §5), `validate`,
`doctor.diagnose`, and `introspect` directly, and keeps its own names for
everything a person sees: its registry can be `config/tracks.toml`, its
environment variables its own, its commands under its own binary. The
`TINA_*` variables and the `tina.toml` default are conveniences of the `tina`
command, not the contract; the `$WORK_ITEM_KEY` token and the outcome
instructions in the prompt are the contract, because tracks are written
against them. Text Tina writes where a person will read it — the write-back
comment on a work item — names no runner for the same reason.

#### Execution callbacks

`cli.run_item` accepts three optional keyword-only callbacks. Existing positional
arguments are unchanged. The public callable types live in `tina.execution`:

```python
runner(config: HarnessConfig, prompt: str, workdir: Path, *,
       model: str | None, env: dict[str, str] | None) -> HarnessResult
capture(session_dir: Path | None, artifacts_dir: Path | None, item: str) -> None
verifier(report: OutcomeReport) -> OutcomeReport
```

Each omitted callback (or explicit `None`) resolves at invocation time to
`tina.harness.run`, `tina.harness.capture`, or `tina.verify.verify`, respectively.
Callbacks can be overridden independently. They are library dependency injection,
not harness plugins: no registry, CLI flags, or configuration keys are involved.
Harness commands remain declarative (§12).

Queue and sweep runs use the same lifecycle:

1. After admission and, for queued work, eligibility and claim checks, assemble
   the prompt in a temporary workspace.
2. Call the runner with the selected harness configuration, prompt, workspace,
   effective model (including a one-run override), and track environment table.
   The environment is the track's overrides, not a merged process environment.
   Return `tina.harness.HarnessResult` with a structured report, exit code and
   optional session directory; Tina does not parse harness stdout.
3. Call capture with that session directory, the configured artifacts path and
   item ID (`sweep` for a sweep run), **before workspace cleanup**. Capture is
   called even when either path is `None`; custom capture decides what to retain.
4. Delete the temporary workspace, then pass the report to the verifier. Its
   returned report goes through the existing record and lifecycle write-back
   logic. To record a verification mismatch without losing the agent's claim,
   preserve the report's outcome/details/artifacts and set `verified=False`.

`run_item` also accepts `post_run(track: TrackConfig, item: WorkItem, record: RunRecord) -> None`,
which has no default. It runs once for every queue run that claimed its item, after
the record is logged and `on_failure` is applied, whatever the outcome. A run
error hands it a `failed` record naming the stage that stopped. It is
best-effort like write-back: an exception from it is logged as `post-run hook
failed` and never changes the outcome or replaces a run error. A factory uses
it for what it owes the item's requester after every run, such as a closing
comment. Sweep runs have no item and never call it.

Dry runs and early exits invoke none of these callbacks. Exceptions from custom
callbacks propagate, skip the normal record and outcome write-back, and still
clean up the temporary workspace. After a claim the worker first logs a `run
error` record and applies `on_failure` (see Lifecycle write-back). A claim
already made is not rolled back. The default capture remains best-effort and logs its own failures (§12).

These callbacks provide no isolation of users, secrets, network access or child
processes. Custom execution owns process cleanup, including descendants, before
returning or raising. Custom capture owns safe artifact selection and redaction;
custom verification owns its access and trust policy. Tina continues to own
orchestration, not those policies.

Tina does not own scheduling. There is no open standard for declaring a schedule
that targets native cloud schedulers, and cron dialects are not even portable
across them (EventBridge uses 6 fields with `?` and a year; GCP, k8s, and
Cloudflare use 5-field unix). So cron is not a mode — it is an external scheduler
calling `tina dispatch`. Cloud Scheduler, EventBridge, k8s CronJob, systemd
timers, and GitHub Actions `schedule:` all work without Tina knowing.

A REST/webhook entrypoint is deliberately deferred. It needs a long-lived
listener, auth, payload validation, and a normalize path per source, and it only
pays off when reaction latency matters more than poll latency.

---

## 4. Tracks

A track is `Source -> Skill -> Result`.

| Track | Source | Skill | Result |
|---|---|---|---|
| Vulnerability | Jira ticket (VUL, open, unassigned) | Remediate | PR linked on ticket, *or* discovery comment on ticket |
| Bug | Jira ticket filed | Triage | Respond on ticket |
| Spike | Linear ticket | Discovery work | Confluence document |
| New data pipeline | Asana ticket | Discover where to make the change | New DBT config |

Reading across the examples:

- **Source** is always a ticket tracker, selected by a query. The tracker varies
  (Jira, Linear, Asana), so the source is an adapter plus a query string.
- **Skill** is the agent work. It is the variable part.
- **Result** is an artifact in some other system. In most examples the result
  system is not the source system.

The agent produces the result with its own tools. Tina never writes it. So
`result` is a declaration, not a runtime component — useful for verification and
for knowing which credentials the image needs.

One track can produce different results per run: the vulnerability track
ends in a PR link or a discovery comment depending on what it finds. Results are
not 1:1 with tracks.

### Structured query inputs

Most tracks are one query shape where a list changes: a project plus the set
of opted-in teams, a repo plus a label set. A track may give the parts instead
of the query, and Tina builds it (`tina.query`):

```toml
[vul]
source = "jira"
project = "VUL"
extra = "labels not in (wontfix)"
[vul.filters]
Team = ["Payments", "Search"]     # onboarding a team is one line

[smoke]
source = "github"
repo = "acme/api"
labels = ["needs-triage"]
```

The builder owns the invariants every track would otherwise re-type into every
query string: the queued status, unassigned, not blocked, not claimed, oldest
first. Under `claim = "assign"` with a `claim_transition`, bot-held items still
in the queued status are offered back — the transition, not the assignee, is
what excludes an item, so one still queued was reopened upstream. Every value
interpolated is validated at load (charset, shape): a team name with a quote
in it is at best a broken query. `query` remains the full override for
anything that does not fit; a track may not set both. The one exception is
`filters` on a Jira track: alongside a full `query` it narrows that query,
wrapped as `(<query>) AND "Field" in (...)` ahead of any `ORDER BY`, and adds
none of the builder's invariants. A query that selects existing items rather
than a work queue (several projects, closed or assigned items, a different
sort) keeps its own JQL and still onboards teams with one array edit.

A Jira track may also set `handoff_label`
([ADR-020](adr/020-handoff-label.md)). Tina then ORs a second branch onto the
query, built or full: `(<query>) OR (labels = "<handoff_label>" AND
statusCategory != Done)`, with `project = <project>` added when the track
names one. The branch ignores status, `filters`, assignee, and the claim and
blocked markers, so a person or another track can hand one ticket to the track
by labeling it: a retry of a Blocked ticket, a team outside `filters` trying
the track, or a router picking a track. Each handoff label belongs to one
track.

### Sweep tracks

Not every useful track has a queue: scan recent job executions and file an
issue per failure signature, sweep for stuck claims, produce a periodic
report. `mode = "sweep"` declares such a track
([ADR-015](adr/015-sweep-tracks-run-without-a-work-item.md)). Its `dispatch`
enqueues exactly one worker with no item and runs no query; `--limit` does not
apply, though the control file still gates it — paused wins, and a sweep
launch counts as one worker against `max_concurrency`. Its `run` takes no
`--item`, skips the source, the claim, and the eligibility re-check, and
omits the work-item block from the prompt. The outcome contract, verification,
and the run record are unchanged; the record carries a stable `sweep` marker
where the item id would be. Discovering the work, deduplicating it against
what was already filed, and delivering it is the skill's job. Queue keys
(`source`, `query`, claim and failure policy) are invalid on a sweep entry
and rejected at config load.

---

## 5. Dispatch and worker

Two roles, one image.

**Dispatcher** runs the source query, takes up to N items, and enqueues N worker
jobs through an executor. It never runs an agent.

N is a budget over live workers, not launches per call:
`max(0, ceiling − in flight)`, where in flight is what the executor's
`running()` reports for the track
([ADR-016](adr/016-dispatch-budgets-by-live-executor-state.md)). Without the
subtraction, a 15-minute scheduler launching the full limit against hour-long
runs multiplies the knob by four to twelve. Items already in flight are
skipped, not re-enqueued — the dedupe `claim = "none"` tracks need, since
their query still matches an item a worker holds. The execution list is
queried fresh each cycle and never stored; the same gate holds a sweep
dispatch while its one worker is still out. A dry run builds no executor, so
it assumes zero in flight and says so when that is an assumption rather than
a fact.

The ceiling comes from three knobs, each at a different tier. The track's own
`max_concurrency` is declaration: a track that sets one has opted out of the
fleet knob, and only `paused` still stops it. Otherwise the control file's
`max_concurrency` applies — policy, changed without a deploy. `--limit` on
the command line can only lower whichever of those applies. With none of the
three set, the ceiling is 1. The dispatch record names which knob won, so a
cycle that launched fewer workers than expected is explainable from the log.

Above the per-track ceilings, the control file's `max_in_flight` and
`max_launches` bound the whole call ([control.md](control.md)). A multi-track
dispatch counts and queries every track first, then grants launches
round-robin under those bounds, from a starting track derived from the call's
time rather than stored state (I4).

A deployment may also hand `dispatch_track` a **governor**
([ADR-017](adr/017-governor-seam.md)): an object asked once per cycle for a
lower cap, and told afterwards what the cycle did — the ceiling, the cap that
applied, workers in flight, the budget, items matched, launches made. That is
the seam for adaptive throughput — halve on a failure burst, climb on healthy
deep-backlog cycles — reading signals Tina does not model. Tina ships no
governor; it can only lower the ceiling, and one that raises is treated as
absent for the cycle.

`dispatch` takes `--track` more than once, so a deployment runs one scheduler
per distinct cadence rather than one per track. The control policy is read
once per call, and paused still exits before any source is built. Each track
then runs in isolation, a few at a time, with its own error handling and
deadline: a track that raises — disabled and unknown tracks included — or
overruns logs one error record carrying its `track`, the rest still dispatch, and the call
exits 1. Queries to one source are spaced apart so tracks sharing a token stay
inside its search limit (GitHub: 30 a minute). The governor is still asked per
track, so a deployment governor may see several tracks in one process, from
several threads at once.

**Worker** takes a single work item identifier, claims it, runs the agent once,
and records the outcome. One item = one run = one container = one log stream.

Throughput scales by fanning out workers, not by concurrency inside a single
process. A dispatcher invocation stays short and bounded; only workers are long
and variable, which keeps them clear of scheduler timeouts.

```mermaid
flowchart TB
    sched["external scheduler"] --> disp

    subgraph disp["tina dispatch"]
        q["run source query"]
        n["take up to N items"]
        enq["enqueue N jobs<br/>via executor"]
        q --> n --> enq
    end

    enq --> w1["tina run --item A"]
    enq --> w2["tina run --item B"]
    enq --> w3["tina run --item C"]

    subgraph w1g["worker"]
        c["claim item"]
        p["assemble one-shot prompt"]
        h["invoke agent harness"]
        v["read outcome.json<br/>verify artifacts<br/>record"]
        c --> p --> h --> v
    end

    w1 --> w1g

    style disp fill:#e8f0fe,stroke:#4285f4
    style w1g fill:#e8f0fe,stroke:#4285f4
```

---

## 6. High level architecture

```mermaid
flowchart TB
    subgraph outer["tina"]
        direction TB
        entry["CLI<br/>dispatch · run"]
        cfg["config<br/>source → skill → result"]
        get["get work items"]
        claim["claim it"]
        invoke["invoke agent harness<br/>(one-shot prompt + work item)"]
        record["read outcome.json,<br/>verify, record"]
    end

    subgraph inner["harness"]
        direction TB
        prompt["track skill"]
        classify["classify work item"]
        subA["branch A"]
        subB["branch B"]
    end

    src[("source<br/>Jira · GitHub Issues")]
    dst[("result<br/>GitHub · Confluence · DBT · ticket")]

    entry --> get
    cfg --> get
    get --> claim
    claim --> invoke
    invoke ==>|"work item"| prompt
    prompt --> classify
    classify --> subA
    classify --> subB
    subA -.-> dst
    subB -.-> dst
    subA ==>|"outcome.json"| record
    subB ==>|"outcome.json"| record
    get <-.->|"query"| src
    claim -.-> src
    record -.->|"artifact exists?"| dst

    style outer fill:#e8f0fe,stroke:#4285f4
    style inner fill:#fef3e8,stroke:#f4a742
```

---

## 7. Two levels of dispatch

Two dispatch decisions, at different levels, working differently:

| | Track selection | In-skill classification |
|---|---|---|
| **Decides** | which track handles this queue | which branch handles this item |
| **Mechanism** | query in config | rules inside the skill's prompt |
| **Determinism** | deterministic | agentic |
| **Owned by** | Tina | the skill |
| **Auditable by** | reading config | reading the transcript |

```mermaid
flowchart LR
    q1["JQL: project = VUL"] -->|deterministic| t1["remediate"]
    q2["JQL: project = BUGS"] -->|deterministic| t2["triage"]
    t1 -->|agentic| s1["code change → PR"]
    t1 -->|agentic| s2["infra → ticket comment"]

    style q1 fill:#e8f0fe
    style q2 fill:#e8f0fe
    style t1 fill:#fef3e8
    style t2 fill:#fef3e8
    style s1 fill:#fef3e8
    style s2 fill:#fef3e8
```

Tina never inspects the content of a work item. It only knows the item matched a
query. All judgment about what the item actually is happens inside the track.

---

## 8. Source adapters

| Operation | Used by | Purpose |
|---|---|---|
| `query()` | dispatcher | run the configured query, return work items |
| `claimed(q)` | `status` | the same query with its unclaimed clause inverted: what workers hold now |
| `matches(item_id, q)` | worker | re-check the whole query against one item at worker start |
| `claim(item)` | worker | mark the item as taken; fail if already claimed |
| `annotate(item, comment)`, `block(item)` | worker | lifecycle write-back after a bad run (§15) |
| `login()` | `doctor` | one authenticated read — who the credentials act as — and nothing else |
| `normalize(payload)` | deferred | turn an inbound webhook payload into a work item |

> **Proposed:** connectors become executables speaking these nine calls as a
> small JSON-RPC protocol over stdio, configured like harnesses
> (`[sources.<name>] command = [...]`), so a connector can be written in any
> language and live outside this repository —
> [ADR-019](adr/019-connectors-are-processes.md),
> [connector-protocol.md](connector-protocol.md). A `[sources.<name>]` table
> shadows the built-in adapter of the same name: `tina-source-github`, shipped
> with Tina, is the first connector through the door (`tina.connector` is the
> client and the server loop; `tina.connectors.github` the connector).

Credentials come from the environment: `JIRA_BASE_URL`, `JIRA_EMAIL`,
`JIRA_API_TOKEN`; `GITHUB_TOKEN`, or `GH_TOKEN` — the GitHub CLI's spelling —
when that is what the image already carries. The bot's own identity is
configured (`JIRA_BOT_ACCOUNT_ID`, `GITHUB_BOT_LOGIN`) or looked up once from
the credentials (`/myself`, `/user`), so a deployment that rotates the bot
account changes one secret and nothing else.

Short-lived credentials are the deployment's scheme, not Tina's, but Tina
makes one possible: `GITHUB_TOKEN_COMMAND` names a command whose stdout is
the current token — a credential helper the image already ships for the
agent's own tools. Tina runs it to start and again when GitHub answers 401
mid-run (a token that aged out during an hour-long run), then retries the
request once; artifact verification does the same. Nothing is minted by
Tina, and a deployment with long-lived tokens sets nothing.

`matches` is the eligibility re-check: between dispatch and worker start an
item can be assigned, closed, labeled, or worked by a human, and only the
claim would notice — and only the assignee case. The worker re-checks the
full track query scoped to the one item, before claiming, and exits
`no_action_needed` when it no longer matches. Re-checking the whole
predicate rather than existence is the point: it works for every exclusion
mechanism, and under `claim = "none"` it is the only guard. Jira evaluates
it as one search (`(query) AND key = <item>`, ORDER BY stripped); GitHub
search has no number qualifier, so the adapter fetches the issue and
re-checks the structured qualifiers in code: state, `no:assignee`, `label:`,
and `milestone:`. Qualifiers that cannot change after dispatch (`repo:`,
`is:issue`, `author:`) pass; any other term raises, because an unchecked
mutable condition must not pass as satisfied.

Transient tracker failures are retried inside the adapters' request layer
rather than surfaced, because the failure is intermittent and looks like an
empty backlog — the wrong thing to be ambiguous about. Each adapter declares a
few retry rules: a status match, an optional body marker, and a ladder of
waits. GitHub retries its secondary rate limit — a 403 carrying the documented
marker — once after the documented minimum wait (60s), and 502/503/504 on a
short ladder (2s, then 8s). Jira retries server errors on the same short
ladder, and a 429 once, honoring a numeric `Retry-After` up to the minute the
ladder allows. No other 4xx is ever retried, and a failure that outlives its
ladder raises with the original status and message.

GitHub work items are identified as `owner/name#N` — an issue's identity is
its repo and its number, and the qualified form is unambiguous in a run
record or a log line. Every entry point also accepts the bare number.

v1 ships **Jira** and **GitHub Issues**. Two adapters, not one — a single
implementation makes the interface accidentally Jira-shaped, and an OSS project
that cannot be tried without a Jira instance will not get used. GitHub Issues is
the demo path.

---

## 9. Claiming

The tracker is the ledger. Tina holds no persistent state — no database, no local
state file, restartable containers, multiple invokers safe by default.

**The worker claims, not the dispatcher.** Claiming assigns the ticket to the bot
user or applies a label, and the configured query excludes claimed items — which
is what `unassigned = TRUE` is already doing in the work implementation.

The claim strategy is per track ([ADR-014](adr/014-claim-policy-per-track.md)):
`claim = "assign"` (default) assigns the bot, idempotently — an item the bot
already holds re-claims rather than deadlocking. `claim = "label"` applies
`claim_label` instead, for deployments whose tokens cannot assign; the query
must exclude the label, and `claimed()`/`status` invert that negated label
token rather than the assignee clause. `claim = "none"` skips claiming
entirely — dedupe is the query's job. On Jira, `claim_transition` names a
status transition applied after a successful claim. A claimed item then leaves
the status the query reads, and the transition names a move rather than a
destination status, so `claimed()`/`status` refuse the in-flight count on such
a track instead of reporting one that misses every held item.

A ticket carrying the track's `handoff_label` is claimed by consuming it: one
write removes the label and, under `claim = "label"`, adds `claim_label`, and a
re-read confirms both. A claim label already present does not refuse a
handoff. Under `claim = "assign"` the label is consumed and then the usual
assignee claim runs, so a ticket another user holds still refuses.
Under `claim = "none"` consuming the label is the whole claim. `claimed()`
leaves out tickets that still carry the handoff label, since those are queued,
not held.

This is a choice between failure modes:

| | Failure mode |
|---|---|
| Worker claims | dispatch can enqueue an item twice; losers exit `no_action_needed`. Self-healing. |
| Dispatcher claims | no duplicates, but a dispatcher dying mid-loop leaves items claimed and unworked, needing a sweeper. |

Self-healing wins. Duplicate containers that exit in seconds are cheap; stuck
items need human recovery.

Consequence: worker start is `claim() → if already claimed, exit
no_action_needed`. That check needs to be atomic enough per tracker to not
double-run. Neither tracker offers a conditional write, so both claims are
write-then-verify. Jira's assignee write is unconditional and overwrites a
person who assigned the issue between the claim's read and its write, so the
claim then reads the issue changelog, which records what each write replaced:
when the bot's write replaced another account, the claim refuses and reassigns
that account unless the issue has moved on again. The issue is briefly
assigned to the bot, but the person keeps it, and the worker exits
`no_action_needed` without starting the harness. A second worker for the same
bot writes no change, so both proceed — the tolerated duplicate. GitHub's
assign API is an idempotent add with no conditional, so GitHub claiming is
racy — mitigate with assign-then-reread, and exit `no_action_needed` if not
the sole assignee. A small window remains, which is acceptable because
duplicate workers are already the tolerated failure mode.

---

## 10. Executors

The executor is how the dispatcher enqueues workers, and the only thing that
knows which of them are still running.

| Executor | Mechanism |
|---|---|
| `local` | subprocess. Dev and CLI use. |
| `cloudrun` | create a Cloud Run job execution against the same image. |
| `sandbox` | stateful, forkable, pauseable/resumable sandbox via `SandboxDriver` (`StatefulExecutor`). |

`running(track)` reports the track's workers still in flight, one item id per
worker, with the stable `sweep` marker standing in for an item-less one — the
count the dispatch budget subtracts (§5). `local` returns an empty list
honestly: its workers finish inside `enqueue`. For the same reason `local`
enqueue means completion: a worker that exits nonzero or dies on a signal is a
failure of Tina or the worker, so `enqueue` raises `ExecutorError` and dispatch
exits 1 without logging the item as enqueued. An agent reporting `failed` still
exits 0 and is not an error. `cloudrun` lists the job's
executions newest first, keeps the ones with no completion time, and reads
the item id back from the args overrides `enqueue` set. It stops paging at
executions created more than `in_flight_window` seconds ago (default 86400,
Cloud Run's longest task timeout), so a quiet track's live worker is still
counted behind any number of newer executions from busy tracks on a shared
job. Set the window to the longest a worker can run: task timeout times
`max_retries + 1`. A multi-track dispatch shares one executor and counts inside
its `snapshot()`, so tracks on one job cost one listing per call; nothing is
kept between calls.

v1 ships both. `local` is not optional — it is how anyone tries Tina. A single
executor would make the interface accidentally Cloud Run-shaped. k8s Jobs, ECS,
and others come later.

The Cloud Run Admin API sheds load with 503 UNAVAILABLE and fails transiently
with 500 INTERNAL, so `cloudrun` retries `run_job` and `list_executions` on a
2s, 8s, 20s ladder — the executor-side counterpart of the source adapters'
transient retry (§8). A listing that fails mid-page restarts from the newest
execution. Any other failure raises immediately. A `run_job` that returned 500
after creating the execution can start a second worker for the item; a
claiming track's worker-side claim makes the second one exit.

### Stateful sandbox executors

`sandbox` extends the executor layer with an optional `StatefulExecutor`
protocol and a backend `SandboxDriver` contract (`fork`, `exec`, `pause`,
`resume`, `checkpoint`, `destroy`, `status`, `list_sandboxes`, plus an optional
`AsyncSandboxDriver.launch` for non-blocking remote dispatch). Ephemeral
executors (`local`, `cloudrun`) keep the minimal `Executor` protocol unchanged.

Configured under `[executors.sandbox]`, a sandbox executor selects a lifecycle
mode (`ephemeral`, `persistent`, or `fork-per-task`), optional idle pause and
TTL timers, golden checkpoint references (default or per-track), and optional
`[executors.sandbox.egress_proxy]` settings (proxy endpoint, CA bundle path,
scoped per-turn token hook, and explicit env allowlist/denylist so raw host
credentials are never forwarded into untrusted sandboxes). On follow-up turns
for the same `(track, item_id)`, paused sandboxes resume and fall back to a
fresh fork from the golden checkpoint when missing, expired, or failed;
concurrent turns on an active sandbox raise `SandboxLeaseError`. Built-in
`local` (filesystem and subprocess) and `memory` drivers provide deterministic
reference implementations; external microVM drivers plug in via
`sandbox_driver`, `sandbox_drivers`, or the `tina.sandbox_drivers` entry-point
group.

---

## 11. Guardrails

Tina is an agent runner with a small number of constraints. Today there are two:

1. **One-shot prompt.** No interactive loop. The agent gets the work item and the
   track prompt, runs once, exits.
2. **Container tool surface.** The agent can only do what is installed in the
   image. Currently one image for all tracks.

---

## 12. Harness adapters

Every supported harness is a CLI. The adapter builds argv, passes the prompt,
runs a subprocess, and collects the result — small enough to be declarative
config rather than a code plugin:

```toml
harness = "pi"                  # which one to use

[harnesses.pi]
command = ["pi", "-p", "@{prompt_file}"]

[harnesses.claude]
command = ["claude", "-p", "@{prompt_file}", "--output-format", "json"]
```

Singular `harness` selects; plural `[harnesses.<name>]` defines. TOML will not let
one key be both a string and a table, so the two cannot share a name. `executor`
and `[executors.<name>]` work the same way.

The command may reference four placeholders: `{prompt_file}`, `{outcome_dir}`,
`{model}`, and `{session_dir}`. A command referencing `{model}` requires every track to set
`model` — small fast models for triage tracks, frontier ones for code-change
tracks — and a track setting `model` under a command that never references it
is equally a config-load error, because the value would silently not reach the
harness.

A top-level `models` list names the models the deployment has enabled, as
the exact strings `{model}` takes. Tina never parses a model reference — its
grammar is the harness's — so the list is matched literally. When set, every
track's `model` and every `run --model` override must be in it, checked at
config load: a model the provider does not serve this deployment fails every
run of the track that names it, from inside the harness where nobody is
looking. The same list is what `doctor` proves answers (§3): one trivial
prompt through the real command per model, with a harness retry marker in the
output counting as an answer — the request reached the model. Unset means
unconstrained.

The assembled prompt opens by naming the absolute skill directory. Skills past
a few hundred lines are multi-file (`paths/`, `references/`, `scripts/`), the
agent runs with its working directory set to the run's temp workdir, and
without the anchor every relative reference in the skill resolves nowhere.
`SKILL.md`'s leading YAML frontmatter is stripped before inlining — it is
adapter metadata, not prompt content. One token is substituted in the skill
body: `$WORK_ITEM_KEY` becomes the item's tracker identifier, so a router can
open with "Work item: $WORK_ITEM_KEY" without parsing the JSON block that
follows. It is the only runner token; `tina validate` rejects any other bare
`$TOKEN` in prose.

A harness table may carry `retry` rules: output markers that mean the
failure clears on its own — a model provider shedding load, a per-minute
quota — and a ladder of waits, one retry per entry, each a finite,
nonnegative number of seconds checked at load. Rules are tried in
configured order, most specific first, and the first that matches decides the
schedule; once its ladder is spent the failure stands. The harness's output
goes to stderr either way, since stdout is Tina's JSON records. With rules
set, it is relayed line by line so the markers can be seen; without rules it
is sent straight to stderr unread, and the harness runs exactly once. Tina
still never *parses* that output for an outcome: a marker is a reason to run
again, not a report. The harness timeout (`TINA_HARNESS_TIMEOUT`, an hour by
default) bounds the whole run — every attempt and every wait between them —
not each attempt, because the run holds its claim for as long as it lasts; a
wait that would reach the deadline is not slept, and the run fails as timed
out. It holds while the output is relayed, whether the harness writes
continuously, writes nothing, or stops mid-line: on expiry the process is
killed and reaped. A `doctor` probe gets the same treatment under its own
timeout.

`{session_dir}` is where the harness leaves its session — the transcript, tool
calls, and token costs the final message never shows. A command referencing it
gets a fresh directory per run; one that never references it gets no directory
created. The worker's temp directory deletes the session on the way out, so
the optional top-level `artifacts_dir` key names where to keep it: after the
harness exits, whatever landed in the session directory is copied to
`<artifacts_dir>/<item>/` (`sweep` for a sweep run), for any outcome. The copy
is best-effort — a capture failure is logged and never fails the run — and the
destination is just a path, so a bucket mount works with no cloud code in
Tina, the same reasoning as the control file. `artifacts_dir` unset skips the
copy silently; `{session_dir}` still substitutes, so one harness table works
in both environments. Text files are scrubbed of credential material on the
way (`tina.scrub`): a transcript records tool output verbatim, and an agent
that prints its environment lands every token it holds in one. Redaction is by
shape — GitHub and Atlassian tokens, JWTs, Basic auth, PEM keys — so the
scrubber holds no secrets of its own.

**Tina does not parse harness stdout.** Each harness reports differently, and
parsing per-harness output is where swappability rots. Instead Tina passes an
output path in the prompt and instructs the agent to write `outcome.json` there
before finishing. The same absolute path is exported to the harness process as
`TINA_OUTCOME_PATH`, and the prompt tells the agent to write through it: an
agent whose shell has `cd`-ed elsewhere, or that retypes the temp directory's
random name, otherwise writes a report Tina never finds. Every harness can
write a file, so the contract is harness-independent. Exit code is the fallback for "the agent died before
writing."

---

## 13. Outcome contract

Model what Tina should do next, not what happened.

```json
{
  "outcome": "resolved | no_action_needed | needs_human | failed",
  "details": "free-form prose — unmodeled, as much as it wants",
  "artifacts": [{ "kind": "github:pr", "url": "..." }]
}
```

Four terminal states. Permission failures are `failed` plus a prose string — that
never needed a rich type, it needed somewhere to put text. `needs_human`
separates "this run broke" from "this run correctly concluded a person must
decide," which is where the infra branch lives permanently.

Inputs can be constrained; outputs resist a contract, because real runs terminate
in wildly varying ways. This is why only the enum is modeled and `details` stays
prose.

---

## 14. Verification

When `outcome` is `resolved` and `artifacts` are declared, Tina confirms each
artifact exists. The other three states have nothing to check.

v1 does a **generic** check: HTTP GET each URL using credentials already in the
environment. This catches the dominant failure — an agent reporting `resolved`
with a PR URL it never opened — for very little code. Typed per-`kind` verifiers
(PR is open, targets the right repo, is non-empty) would be a third adapter
family alongside sources and executors, and would triple the v1 surface to catch
failures not yet observed.

On mismatch, do not overwrite the agent's report. Record `outcome: resolved` plus
`verified: false`, and flip the effective status to `needs_human`. Preserving the
claim is what makes it possible to debug a track that lies.

Tina needs read credentials for result systems, which it does not need today.
They are already in the image for the agent, so this is env reuse rather than new
secrets plumbing.

---

## 15. Configuration

```toml
harness = "pi"                  # selects [harnesses.pi]
executor = "cloudrun"           # selects [executors.cloudrun]
tracks_dir = "tracks"           # where napoln installed the skills
models = ["claude-sonnet-x", "gemini-flash-y"]   # what {model} may be; unset = anything

[harnesses.pi]
command = ["pi", "-p", "@{prompt_file}"]

[executors.cloudrun]
project = "acme-prod"
region = "us-central1"
job = "tina-worker"         # the default job; may carry {track} for one job per track
jobs = { vul = "tina-worker-large" }   # optional: tracks on another job (a size class)
timeouts = { vul = 10800 }   # optional: seconds, sent as overrides.timeout on RunJob
in_flight_window = 86400     # optional: how far back running() looks; >= every timeout

[vul]
source = "jira"
query = "project = VUL AND status = Open AND assignee IS EMPTY"
track = "remediate"         # skill under tracks_dir; defaults to the key
result = "github:pr"        # declaration only
max_concurrency = 4         # this track's cap on live workers; opts out of the fleet knob

[bug]
source = "github"
repo = "acme/api"           # required for the github source
query = "repo:acme/api is:issue is:open no:assignee label:bug"
track = "triage"
result = "github:issue-comment"
```

Every table that is not `harnesses` or `executors` is a track, keyed by its
table name. Unknown keys are rejected rather than ignored.

A track may carry an optional `[<track>.env]` table: literal strings merged
over the inherited environment for the harness subprocess only. Track skills
ship scripts, and those scripts read configuration from the environment —
marker label names, bot identities, feature switches. Names are validated at
load (uppercase letters, digits, and underscores, starting with a letter),
and the `TINA_*` namespace is reserved. The values stay literals: a catalog
of runner-provided values is a consumer concern.

The work implementation this is derived from used a Jira-bound schema:

```toml
[vul]
track = 'tracks/vul'
jql = "project = VUL AND status in open and unassgined = TRUE"
```

`jql` binds the schema to one tracker. `source` + `query` generalizes it. The
`track` key survives by name, but the modern one drops the directory prefix:
`tracks_dir` owns the path, so the value is the bare skill name.

### Runtime policy

`tina.toml` declares what exists and changes at deploy speed. Runtime gates —
`paused`, `max_concurrency` — are policy, a different tier: they change in
minutes, without a deploy, by whoever holds the pager. Policy lives in a
separate control file, read fresh by the dispatcher every cycle, failing
closed. The plane split and its invariants are argued in
[ADR-011](adr/011-control-plane-data-plane-split.md); the file's transport —
a path Tina reads, never an object Tina fetches — in
[ADR-012](adr/012-control-file-is-a-path.md). Per-platform mount recipes are
in [control.md](control.md).

### Lifecycle write-back

A bad run must leave a trace on the work item, or the next dispatch matches
the same item forever — a poison pill retried every cycle looks like normal
activity in the logs. Per track, `on_failure` decides:

- `"leave"` (default) — the item is untouched and retried next cycle.
- `"annotate"` — the worker comments the effective status, the agent's
  details, and the executor's log link on the item, then applies the source's
  exclusion marker so the configured query stops matching it. The marker is a
  label, `tina-blocked` unless the track sets `blocked_label`; a Jira track may
  instead set `blocked_transition`, and the item moves to that status — the
  query's own `status =` clause excludes it, and humans find the item in the
  workflow state they already watch.

It triggers on *effective* status: `failed`, `needs_human`, and `resolved`
that failed verification. Clean outcomes write nothing.

A worker that claimed an item and then fails itself — the outcome file cannot
be decoded, a custom verifier raises — has no outcome to record. It
logs a `run error` record instead (track, item, the stage that failed, the
error, and the agent's report as written, if there is one, with `verified`
unset), applies the same `on_failure` policy, and exits nonzero: a Tina
failure, not an agent outcome. Failures that need no claim to detect, such as
a missing track skill, are checked before the claim. The track query has to
exclude the marker itself; Tina never rewrites queries. Writing about the run
is lifecycle, the same category as claiming, not a result — the line is drawn
in [ADR-013](adr/013-lifecycle-write-back-is-not-result-writing.md).

---

## 16. Track anatomy

A track pairs a query with a skill. The skill takes a constrained input shape,
and may contain multiple branches, distinguished by classification rules in its
prompt.

Example — the vulnerability track's skill:

```mermaid
flowchart TD
    item["CVE ticket:<br/>package X @ version Y"] --> cls{"classify"}
    cls -->|"code we own"| code["find existing Dependabot PR<br/>↓<br/>verify it's actually sufficient<br/>↓<br/>link it to the ticket<br/>↓<br/>(create PR if none exists)"]
    cls -->|"infra we don't own<br/>maybe not in source control"| infra["discovery<br/>↓<br/>comment findings on ticket"]
```

---

## 17. Distribution

Three artifacts, of which this repo is one:

```mermaid
flowchart LR
    core["**tina**<br/>OSS, this repo<br/>no tracks"]
    ref["**reference tracks**<br/>public, copyable"]
    consumer["**consumer repo**<br/>per-company, private"]
    run["running factory<br/>in company infra"]

    core -->|"reference Dockerfile"| consumer
    ref -->|"napoln add"| consumer
    consumer -->|"IaC deploy"| run

    style core fill:#e8f0fe,stroke:#4285f4
```

Tracks are installed with [napoln](https://github.com/raiderrobert/napoln),
since they are a kind of skill. **Tina contains no fetching code**: the consumer's
image build runs `napoln install`, skills land on disk, and Tina reads them from
a directory. Versioning, pinning, and three-way-merge upgrades are napoln's job.

---

## 18. v1 scope

| Area | v1 |
|---|---|
| Language | Python |
| Entrypoints | CLI only — `dispatch`, `run` |
| Scheduling | not owned; external schedulers call `dispatch` |
| Concurrency | one item per worker; fan out via executor |
| Sources | Jira, GitHub Issues |
| Executors | `local`, `cloudrun` |
| Harnesses | pi (reference), Claude Code |
| Claiming | worker claims; tracker is the ledger; no persistent state |
| Verification | generic artifact-URL existence check |
| Tracks | none shipped; installed via napoln |

Deferred: REST/webhook entrypoint, `normalize(payload)`, typed result verifiers,
per-track images, Linear and Asana adapters, k8s and ECS executors. The
stuck-claim sweeper, once deferred here, is now expressible as a sweep track
(§4) rather than Tina code.

---

## 19. Prior design

This repo previously documented a three-layer agent harness toolkit (`tina-ai`,
`tina-agent`, `tina`) with a long-lived polling autonomous loop. That design is
superseded by this document and recoverable from git history. Shipping a native
harness may be revisited later; it would become another entry in §12 rather than
a change to this architecture.
