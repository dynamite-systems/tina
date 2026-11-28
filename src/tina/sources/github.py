"""GitHub Issues source adapter.

GitHub's assign API is an idempotent add with no conditional, so claiming is
assign-then-reread: the bot must end up as the *sole* assignee. A small race
window remains, which is acceptable — duplicate workers are already the
tolerated failure mode (architecture §9).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import AnyHttpUrl, BaseModel, Field, model_validator

from tina import credentials
from tina.log import get_logger
from tina.models import WorkItem
from tina.sources.base import (
    MAX_RESULTS,
    ClaimPrognosis,
    Matches,
    RetryRule,
    SourceError,
    parse_payload,
    require_env,
    send_with_retry,
    unique,
)

log = get_logger(__name__)

API_BASE = "https://api.github.com"
SEARCH_PATH = "/search/issues"
ACCEPT = "application/vnd.github+json"

#: The qualifier a track query uses to exclude claimed issues.
NO_ASSIGNEE = "no:assignee"

#: GitHub reports its secondary rate limit as a 403 whose body carries this
#: documented phrase. Back-to-back searches trip it easily.
SECONDARY_RATE_LIMIT = "secondary rate limit"

#: The secondary rate limit is retried once after the documented minimum wait
#: — never a hammer; the second refusal is loud. Gateway errors get a short
#: ladder. Every other 4xx is permanent and raises immediately.
RETRY_RULES = (
    RetryRule(status=frozenset({403}), waits=(60.0,), marker=SECONDARY_RATE_LIMIT),
    RetryRule(status=frozenset({502, 503, 504}), waits=(2.0, 8.0)),
)


class SearchParams(BaseModel):
    """Query string for the issues search API."""

    q: str
    per_page: int = 100
    page: int = 1


class User(BaseModel):
    login: str = ""


class Label(BaseModel):
    name: str = ""


class Milestone(BaseModel):
    title: str = ""


class Issue(BaseModel):
    """A GitHub issue, narrowed to what Tina reads.

    `number` is required: an issue without one cannot be claimed or linked, so a
    payload missing it is a broken response rather than a sparse one.
    """

    number: int
    title: str = ""
    body: str | None = None
    state: str = ""
    html_url: AnyHttpUrl | None = None
    #: `{api}/repos/owner/name` — which repo the issue lives in. Search spans
    #: repos, so a result's number means nothing without it.
    repository_url: str | None = None
    assignees: list[User] = Field(default_factory=list)
    labels: list[Label] = Field(default_factory=list)
    milestone: Milestone | None = None
    #: The payload this was validated from, kept for `WorkItem.raw`.
    raw: dict[str, Any] = Field(default_factory=dict, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _keep_raw(cls, data: Any) -> Any:
        return {**data, "raw": data} if isinstance(data, dict) else data

    @property
    def logins(self) -> list[str]:
        return [user.login for user in self.assignees]

    @property
    def label_names(self) -> list[str]:
        return [label.name for label in self.labels]


class SearchResult(BaseModel):
    total_count: int = 0
    incomplete_results: bool = False
    items: list[Issue] = Field(default_factory=list)


class Viewer(BaseModel):
    """`GET /user` — who the token belongs to."""

    login: str = ""


class GitHubSource:
    """GitHub Issues via the REST API."""

    name = "github"

    def __init__(
        self,
        repo: str,
        client: httpx.Client | None = None,
        bot_login: str | None = None,
        api_base: str | None = None,
        blocked_label: str = "tina-blocked",
        claim_policy: str = "assign",
        claim_label: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not repo:
            raise SourceError('github source requires repo = "owner/name" on the track')
        self.repo = repo
        self._sleep = sleep
        self.blocked_label = blocked_label
        self.claim_policy = claim_policy
        self.claim_label = claim_label
        self.api_base = (api_base or os.environ.get("GITHUB_API_URL") or API_BASE).rstrip("/")
        self._bot_login = bot_login or os.environ.get("GITHUB_BOT_LOGIN")
        # A deployment minting short-lived tokens names the command that
        # produces one; it is re-run on a 401 and the request retried once.
        self._token_command = credentials.token_command(credentials.GITHUB_TOKEN_COMMAND)
        if client is None:
            token = self._fresh_token() or require_env("GITHUB_TOKEN", "github", "GH_TOKEN")
            client = httpx.Client(
                headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT},
                timeout=30.0,
            )
        self.client = client

    def _fresh_token(self) -> str | None:
        """Run the token command, when there is one."""
        if self._token_command is None:
            return None
        return credentials.run_token_command(self._token_command, credentials.GITHUB_TOKEN_COMMAND)

    @property
    def bot_login(self) -> str:
        """Who we are. Configured, or looked up once from the token."""
        if not self._bot_login:
            viewer = parse_payload(Viewer, self._request("GET", "/user"), "github", "/user")
            self._bot_login = viewer.login
            if not self._bot_login:
                raise SourceError("github: could not determine the bot login from GET /user")
        return self._bot_login

    def login(self) -> str:
        """`GET /user`: the token works, and this is who it acts as."""
        return self.bot_login

    def query(self, q: str) -> list[WorkItem]:
        """Page through the search while GitHub links a next page.

        Search serves at most `MAX_RESULTS` for any query, so that is where
        paging stops; a next link or a larger `total_count` still standing,
        or a page GitHub marks `incomplete_results`, then marks the result
        truncated.
        """
        items: list[WorkItem] = []
        incomplete = False
        params = SearchParams(q=q)
        while True:
            response = self._request("GET", SEARCH_PATH, params=params.model_dump())
            result = parse_payload(SearchResult, response, "github", SEARCH_PATH)
            for issue in result.items:
                self._check_repository(issue)
            items.extend(self._to_item(issue) for issue in result.items)
            incomplete = incomplete or result.incomplete_results
            more = "next" in response.links and bool(result.items)
            if not more or len(items) >= MAX_RESULTS:
                break
            params.page += 1
        items = unique(items)
        truncated = (
            incomplete or more or len(items) > MAX_RESULTS or result.total_count > len(items)
        )
        return Matches(items[:MAX_RESULTS], truncated=truncated)

    def get(self, item_id: str) -> WorkItem:
        return self._to_item(self._issue(_number(item_id, self.repo)))

    def matches(self, item_id: str, q: str) -> bool:
        """Fetch the issue and re-check the query's structured qualifiers.

        Search has no number qualifier, so the predicate is evaluated in code:
        state, assignee emptiness, `label:` present, `-label:` absent, and the
        milestone — the same token grammar `claimed_search` scans. Qualifiers
        that cannot change after dispatch (`repo:`, `is:issue`, `author:`)
        pass. Anything else is a condition this re-check cannot evaluate, and
        raises rather than passing as satisfied.
        """
        return _matches_qualifiers(self._issue(_number(item_id, self.repo)), q)

    def claim(self, item: WorkItem) -> bool:
        """Take the item under the track's claim policy (ADR-014).

        Assign adds the bot as assignee, then confirms it is the only one. A
        label claim adds `claim_label`, then confirms it stuck — refusing up
        front when the label is already present, since a label carries no
        identity and present always means someone else holds it.
        """
        if self.claim_policy == "label":
            return self._claim_by_label(item)
        number = _number(item.id, self.repo)
        self._request(
            "POST",
            f"/repos/{self.repo}/issues/{number}/assignees",
            json={"assignees": [self.bot_login]},
        )
        return self._issue(number).logins == [self.bot_login]

    def _claim_by_label(self, item: WorkItem) -> bool:
        number = _number(item.id, self.repo)
        if self.claim_label in self._issue(number).label_names:
            return False

        self._request(
            "POST",
            f"/repos/{self.repo}/issues/{number}/labels",
            json={"labels": [self.claim_label]},
        )

        return self.claim_label in self._issue(number).label_names

    def claim_prognosis(self, item: WorkItem) -> ClaimPrognosis:
        """The re-read half of `claim`, with the write that precedes it left off.

        Assignment is an idempotent add, so the bot already holding the issue
        alone is a claim that would succeed — the opposite of Jira, where any
        other assignee refuses. Under label, a present claim label refuses,
        whoever put it there. `bot_login` may cost a `GET /user`; still no
        write.
        """
        issue = self._issue(_number(item.id, self.repo))
        if self.claim_policy == "label":
            if self.claim_label in issue.label_names:
                return ClaimPrognosis(would_claim=False, holder=f"label:{self.claim_label}")
            return ClaimPrognosis(would_claim=True, holder="")
        logins = issue.logins
        if not logins:
            return ClaimPrognosis(would_claim=True, holder="")
        if logins == [self.bot_login]:
            return ClaimPrognosis(would_claim=True, holder=self.bot_login)
        return ClaimPrognosis(would_claim=False, holder=", ".join(logins))

    def claimed(self, q: str) -> list[WorkItem]:
        """The bot's own issues: the track query with its exclusion inverted.

        Which token gets inverted follows the claim policy — `no:assignee`
        under assign, the negated claim label under label. Routed through
        `query`, so this is the same paged `GET /search/issues` a dispatch
        makes. Under `claim = "none"` the bot never holds anything, so the
        answer is an empty list, without a search that would imply otherwise.
        """
        if self.claim_policy == "none":
            return []
        if self.claim_policy == "label":
            return self.query(claimed_label_search(q, str(self.claim_label)))
        return self.query(claimed_search(q, self.bot_login))

    def annotate(self, item: WorkItem, comment: str) -> None:
        """Comment on the issue. Best-effort per the contract: log, never raise."""
        try:
            self._request(
                "POST",
                f"/repos/{self.repo}/issues/{_number(item.id, self.repo)}/comments",
                json={"body": comment},
            )
        except (SourceError, credentials.CredentialError) as exc:
            # A 401 mid-run re-mints the token; a broken mint is still only a
            # failed write-back here, and must not stop the block that follows.
            log.warning("annotate failed", extra={"item": item.id, "error": str(exc)})
            return
        log.info("item annotated", extra={"item": item.id})

    def block(self, item: WorkItem) -> None:
        """Add the exclusion label, `tina-blocked` unless the track overrides it.

        GitHub's label add returns the issue's full label set, so adding one
        it already carries is a no-op rather than an error. Best-effort, like
        `annotate`.
        """
        try:
            self._request(
                "POST",
                f"/repos/{self.repo}/issues/{_number(item.id, self.repo)}/labels",
                json={"labels": [self.blocked_label]},
            )
        except (SourceError, credentials.CredentialError) as exc:
            log.warning("block failed", extra={"item": item.id, "error": str(exc)})
            return
        log.info("item blocked", extra={"item": item.id, "label": self.blocked_label})

    def _check_repository(self, issue: Issue) -> None:
        """Refuse a search result from any repo but the track's.

        `_to_item` names an item by the track's repo, so a foreign result would
        otherwise become a same-number issue here — claimed and written to in
        the wrong place. A result that does not say where it lives cannot be
        told apart from one that does not belong, so it is refused too. The
        URL's path is compared below the API base's own path, so a GHES base
        path and an owner named `repos` both read correctly.
        """
        prefix = urlsplit(self.api_base).path.rstrip("/")
        path = urlsplit(issue.repository_url or "").path
        repo = path.removeprefix(f"{prefix}/repos/") if path.startswith(f"{prefix}/repos/") else ""
        if repo.lower() != self.repo.lower():
            raise SourceError(
                f"github: search returned {repo or 'an issue with no repository'}"
                f"#{issue.number}, outside the track's repo {self.repo}",
                fix=f"Add `repo:{self.repo}` to the track query.",
            )

    def _issue(self, number: str) -> Issue:
        path = f"/repos/{self.repo}/issues/{number}"
        return parse_payload(Issue, self._request("GET", path), "github", path)

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self.api_base}{path}"
        try:
            response = send_with_retry(
                lambda: self.client.request(method, url, **kwargs),
                RETRY_RULES,
                self._sleep,
                "github",
                f"{method} {path}",
            )
            if response.status_code == 401 and self._token_command is not None:
                # The token aged out mid-run. Mint again, retry exactly once; a
                # second 401 is a real refusal and raises like any other.
                self.client.headers["Authorization"] = f"Bearer {self._fresh_token()}"
                response = self.client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise SourceError(f"github: {method} {path} failed: {exc}") from exc
        if response.status_code >= 400:
            raise SourceError(
                f"github: {method} {path} returned {response.status_code}: {response.text[:400]}"
            )
        return response

    def _to_item(self, issue: Issue) -> WorkItem:
        """`owner/name#N`: an issue's identity is its repo and its number.

        Fully qualified so the id is unambiguous in a run record or a log line,
        and so a skill can name the repo without parsing the payload. Every
        entry point accepts the bare number too (`_number`).
        """
        return WorkItem(
            id=f"{self.repo}#{issue.number}",
            source=self.name,
            title=issue.title,
            description=issue.body or "",
            url=issue.html_url,
            raw=issue.raw,
        )


def claimed_search(q: str, login: str) -> str:
    """Swap the `no:assignee` qualifier for the bot, other qualifiers unmoved.

    A whitespace-token scan rather than a regex: `\\bno:assignee\\b` also matches
    inside `label:"no:assignee"`, because the quote supplies the word boundary,
    and would rewrite a label into a qualifier. Exact token equality is the only
    rule that tells the qualifier apart from a literal containing its text.
    """
    tokens = q.split()
    if not any(token.lower() == NO_ASSIGNEE for token in tokens):
        raise SourceError(
            f"github: the track query has no {NO_ASSIGNEE} qualifier to invert: {q!r}",
            fix=f"Add `{NO_ASSIGNEE}` to the track query so dispatch skips claimed issues.",
        )
    return " ".join(
        f"assignee:{login}" if token.lower() == NO_ASSIGNEE else token for token in tokens
    )


def claimed_label_search(q: str, label: str) -> str:
    """Swap the negated claim-label token for its positive, other tokens unmoved.

    The same exact-token scan as `claimed_search`, for the same reason: only
    token equality tells the qualifier apart from a literal containing its
    text. The label value may be bare or quoted. Tokens are quote-aware, so a
    label with spaces — `-label:"in progress"`, as `github_query` builds it —
    is one token, and its positive is quoted for the same reason.
    """
    negated = {f"-label:{label.lower()}", f'-label:"{label.lower()}"'}
    positive = f'label:"{label}"' if any(char.isspace() for char in label) else f"label:{label}"
    tokens = _QUERY_TOKEN.findall(q)
    if not any(token.lower() in negated for token in tokens):
        raise SourceError(
            f"github: the track query has no -label:{label} qualifier to invert: {q!r}",
            fix=f"Add `-label:{label}` to the track query so dispatch skips claimed issues.",
        )
    return " ".join(positive if token.lower() in negated else token for token in tokens)


#: One search token: runs of non-space characters, where a double-quoted span
#: may contain spaces — `label:"needs triage",bug` is one token.
_QUERY_TOKEN = re.compile(r'(?:[^\s"]+|"[^"]*")+')

#: The state qualifiers the re-check understands, in both spellings.
_STATE_QUALIFIERS = {
    "is:open": "open",
    "state:open": "open",
    "is:closed": "closed",
    "state:closed": "closed",
}

#: Qualifiers that were true at dispatch and cannot change afterwards, or that
#: only order results. Negated forms are immutable too.
_IMMUTABLE_QUALIFIERS = frozenset({"is:issue", "is:pr", "type:issue", "type:pr"})
_IMMUTABLE_KEYS = frozenset({"repo", "org", "user", "author", "created", "sort"})


def _matches_qualifiers(issue: Issue, q: str) -> bool:
    """Evaluate the query's structured qualifiers against a fetched issue.

    A `label:` value is a comma list meaning any-of — `label:fix,chore` is
    GitHub search's OR — and its negation excludes an issue carrying any of
    them. Two `label:` tokens AND together, as in search. A token that is
    neither evaluated here nor immutable raises: an unchecked mutable condition
    must not pass as satisfied.
    """
    labels = {name.lower() for name in issue.label_names}
    milestone = issue.milestone.title.lower() if issue.milestone else None
    matched = True
    for token in _QUERY_TOKEN.findall(q):
        lowered = token.lower()
        if lowered in _STATE_QUALIFIERS:
            matched &= issue.state == _STATE_QUALIFIERS[lowered]
        elif lowered == NO_ASSIGNEE:
            matched &= not issue.assignees
        elif lowered.startswith("label:"):
            matched &= bool(_label_values(lowered) & labels)
        elif lowered.startswith("-label:"):
            matched &= not _label_values(lowered.removeprefix("-")) & labels
        elif lowered.startswith("milestone:"):
            matched &= milestone == _milestone_value(lowered)
        elif lowered.startswith("-milestone:"):
            matched &= milestone != _milestone_value(lowered.removeprefix("-"))
        elif lowered == "no:milestone":
            matched &= milestone is None
        elif not _is_immutable(lowered):
            raise SourceError(
                f"github: the eligibility re-check cannot evaluate {token!r} in {q!r}",
                fix="Drop the term from the track query, or express it with state, "
                "no:assignee, label:, or milestone: qualifiers.",
            )
    return matched


def _is_immutable(token: str) -> bool:
    positive = token.removeprefix("-")
    key, _, value = positive.partition(":")
    return positive in _IMMUTABLE_QUALIFIERS or (bool(value) and key in _IMMUTABLE_KEYS)


def _milestone_value(token: str) -> str:
    """The milestone title a `milestone:` token names, unquoted and lowercased."""
    return token.split(":", 1)[1].strip('"')


def _label_values(token: str) -> set[str]:
    """The labels a `label:` token names — one, or a comma list — unquoted and
    lowercased. A label whose own name contains a comma has to be quoted in
    the query; the split does not look inside quotes, an accepted limitation
    for a name that rare."""
    return {part.strip('"').lower() for part in token.split(":", 1)[1].split(",") if part}


def _number(item_id: str, repo: str) -> str:
    """Accept `123`, `#123`, or `repo#123` — all mean issue 123 of `repo`.

    A qualified id naming another repo is refused before any request: the
    adapter only ever addresses `repo`, so honoring the number alone would
    read or write a different issue that happens to share it.
    """
    qualifier, _, number = item_id.strip().rpartition("#")
    if qualifier and qualifier.lower() != repo.lower():
        raise SourceError(f"github: {item_id} is not in the track's repo {repo}")
    return number.strip()
