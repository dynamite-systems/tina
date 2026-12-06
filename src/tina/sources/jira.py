"""Jira source adapter.

Jira has no conditional assignment: the assignee `PUT` overwrites whoever holds
the issue. Claiming reads first, writes, then reads the issue's changelog to
learn what its own write replaced, and hands the issue back when that was
someone else.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel, Field, model_validator

from tina.log import get_logger
from tina.models import WorkItem
from tina.query import ORDER_BY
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

SEARCH_PATH = "/rest/api/3/search/jql"
ISSUE_PATH = "/rest/api/3/issue"
MYSELF_PATH = "/rest/api/3/myself"
#: The changelog endpoint pages oldest first.
CHANGELOG_PAGE = 100
FIELDS = ["summary", "description", "assignee", "status", "labels"]

#: Server errors get a short ladder. A rate limit is retried once, honoring
#: Retry-After up to the minute the ladder allows. Every other 4xx is
#: permanent and raises immediately.
RETRY_RULES = (
    RetryRule(status=frozenset({500, 502, 503, 504}), waits=(2.0, 8.0)),
    RetryRule(status=frozenset({429}), waits=(60.0,), retry_after=True),
)

#: The four spellings of "nobody holds this" that JQL accepts. `IS NOT EMPTY`
#: deliberately does not match: `NOT` is neither `EMPTY` nor `NULL`, so the
#: alternation fails and the query falls through to the error in `claimed_jql`
#: — it means the opposite, and silently inverting it would report the wrong
#: number.
EMPTY_ASSIGNEE = re.compile(r"\bassignee\s*(?:=|\bIS\b)\s*(?:EMPTY|NULL)\b", re.IGNORECASE)


class SearchRequest(BaseModel):
    """The JQL search body. Serialized with Jira's camelCase field names."""

    jql: str
    max_results: int = Field(default=100, serialization_alias="maxResults")
    fields: list[str] = Field(default=FIELDS)
    next_page_token: str | None = Field(default=None, serialization_alias="nextPageToken")


class User(BaseModel):
    """Only the one field claiming compares on."""

    account_id: str | None = Field(default=None, alias="accountId")


class Status(BaseModel):
    name: str = ""


class IssueFields(BaseModel):
    summary: str = ""
    # Atlassian Document Format: a tree Tina flattens rather than models.
    description: Any = None
    assignee: User | None = None
    labels: list[str] = Field(default_factory=list)
    status: Status | None = None


class Issue(BaseModel):
    """A Jira issue, narrowed to what Tina reads. Unknown fields pass through."""

    key: str = ""
    id: str = ""
    fields: IssueFields = Field(default_factory=IssueFields)
    #: The payload this was validated from, kept for `WorkItem.raw`.
    raw: dict[str, Any] = Field(default_factory=dict, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _keep_raw(cls, data: Any) -> Any:
        return {**data, "raw": data} if isinstance(data, dict) else data

    @property
    def identifier(self) -> str:
        return self.key or self.id


class SearchResult(BaseModel):
    issues: list[Issue] = Field(default_factory=list)
    #: Absent, with no token, on a response that does not page.
    is_last: bool | None = Field(default=None, alias="isLast")
    next_page_token: str | None = Field(default=None, alias="nextPageToken")


class Transition(BaseModel):
    """One available workflow transition. `to` is the status it lands in —
    what a track names, since transition names and status names differ."""

    id: str = ""
    name: str = ""
    to: Status | None = None

    def reaches(self, status: str) -> bool:
        wanted = status.lower()
        return self.name.lower() == wanted or (
            self.to is not None and self.to.name.lower() == wanted
        )


class Myself(BaseModel):
    """`GET /rest/api/3/myself` — who the credentials belong to."""

    account_id: str = Field(default="", alias="accountId")
    display_name: str = Field(default="", alias="displayName")


class TransitionList(BaseModel):
    transitions: list[Transition] = Field(default_factory=list)


class ChangeItem(BaseModel):
    """One field change. For a user field, `from`/`to` are account ids."""

    field: str = ""
    field_id: str = Field(default="", alias="fieldId")
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None


class Change(BaseModel):
    author: User | None = None
    items: list[ChangeItem] = Field(default_factory=list)


class ChangelogPage(BaseModel):
    """`GET /rest/api/3/issue/{key}/changelog`, oldest first."""

    total: int
    values: list[Change]


class JiraSource:
    """Jira Cloud REST API v3."""

    name = "jira"

    def __init__(
        self,
        client: httpx.Client | None = None,
        base_url: str | None = None,
        bot_account_id: str | None = None,
        blocked_label: str = "tina-blocked",
        claim_policy: str = "assign",
        claim_label: str | None = None,
        claim_transition: str | None = None,
        blocked_transition: str | None = None,
        handoff_label: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = (base_url or require_env("JIRA_BASE_URL", "jira")).rstrip("/")
        self._sleep = sleep
        self._bot_account_id = bot_account_id or os.environ.get("JIRA_BOT_ACCOUNT_ID")
        self.blocked_label = blocked_label
        self.claim_policy = claim_policy
        self.claim_label = claim_label
        self.claim_transition = claim_transition
        self.blocked_transition = blocked_transition
        self.handoff_label = handoff_label
        if client is None:
            email = require_env("JIRA_EMAIL", "jira")
            token = require_env("JIRA_API_TOKEN", "jira")
            client = httpx.Client(auth=(email, token), timeout=30.0)
        self.client = client

    @property
    def bot_account_id(self) -> str:
        """Who we are. Configured, or looked up once from the credentials."""
        if not self._bot_account_id:
            me = parse_payload(Myself, self._request("GET", MYSELF_PATH), "jira", MYSELF_PATH)
            self._bot_account_id = me.account_id
            if not self._bot_account_id:
                raise SourceError(f"jira: could not determine the bot account from {MYSELF_PATH}")
        return self._bot_account_id

    def login(self) -> str:
        """`GET /myself`: the credentials work, and this is who they act as."""
        return self.bot_account_id

    def query(self, q: str) -> list[WorkItem]:
        """Page through the search by `nextPageToken` until `isLast`.

        Bounded at `MAX_RESULTS`, the same ceiling as GitHub. A token is
        followed unless the page says it is the last; an empty page or a
        repeated token stops the paging. A page still pending then marks the
        result truncated.
        """
        items: list[WorkItem] = []
        request = SearchRequest(jql=q)
        while True:
            body = request.model_dump(by_alias=True, exclude_none=True)
            response = self._request("POST", SEARCH_PATH, json=body)
            result = parse_payload(SearchResult, response, "jira", SEARCH_PATH)
            items.extend(self._to_item(issue) for issue in result.issues)
            token = result.next_page_token
            pending = result.is_last is False or (bool(token) and result.is_last is None)
            more = pending and bool(token) and bool(result.issues)
            if not more or token == request.next_page_token or len(items) >= MAX_RESULTS:
                break
            request.next_page_token = token
        items = unique(items)
        truncated = pending or len(items) > MAX_RESULTS
        return Matches(items[:MAX_RESULTS], truncated=truncated)

    def get(self, item_id: str) -> WorkItem:
        return self._to_item(self._issue(item_id))

    def matches(self, item_id: str, q: str) -> bool:
        """One search: the configured query scoped to the one item.

        The tracker evaluates the whole predicate, so whatever mechanism
        excluded the item — assignment, status, a label — is caught here.
        """
        jql = f'({ORDER_BY.sub("", q)}) AND key = "{item_id}"'
        return bool(self.query(jql))

    def claim(self, item: WorkItem) -> bool:
        """Take the item under the track's claim policy (ADR-014).

        Assign refuses anyone else, assigns the bot, re-reads to confirm the
        write landed, then checks the changelog for what that unconditional
        write replaced (`_overwrote`). An issue the bot already holds
        re-claims successfully. A label claim is the same shape with the
        claim label in place of the assignee — except that a label carries
        no identity, so present always refuses. Under `none` there is nothing
        to take. An issue carrying the track's handoff label
        is claimed by consuming it (ADR-020). Either way, a confirmed claim
        then applies `claim_transition` when the track set one.
        """
        match self.claim_policy:
            case _ if self._handed_off(item):
                taken = self._claim_by_handoff(item)
            case "label":
                taken = self._claim_by_label(item)
            case "assign":
                taken = self._assign(item)
            case _:
                taken = True
        if taken and self.claim_transition:
            self._apply_transition(item)
        return taken

    def _assign(self, item: WorkItem) -> bool:
        assignee = self._issue(item.id).fields.assignee
        if assignee is not None:
            return assignee.account_id == self.bot_account_id

        self._request(
            "PUT",
            f"{ISSUE_PATH}/{item.id}/assignee",
            json={"accountId": self.bot_account_id},
        )

        assignee = self._issue(item.id).fields.assignee
        if assignee is None or assignee.account_id != self.bot_account_id:
            return False
        return not self._overwrote(item)

    def _overwrote(self, item: WorkItem) -> bool:
        """Did the bot's assignment replace someone who took the issue after
        the claim's first read? If so, hand it back to them.

        Jira offers no conditional assignment, so the race cannot be closed
        before the write; the changelog records, server-side, what each write
        replaced. The newest assignee change that made the bot the assignee
        decides. If the bot made it and it replaced another account, the claim
        loses and that account is reassigned, unless the issue has moved on
        again since. If a person made it, handing the issue to the bot, the
        claim stands. A second worker for the same bot writes no change, so
        duplicate workers still both proceed (ADR-004). A failed read, or a
        changelog with no such change in it, raises: an unconfirmed claim must
        not start the harness.
        """
        path = f"{ISSUE_PATH}/{item.id}/changelog"
        page = parse_payload(
            ChangelogPage,
            self._request("GET", path, params={"startAt": 0, "maxResults": CHANGELOG_PAGE}),
            "jira",
            path,
        )
        if page.values and page.total > len(page.values):
            # The last page, at whatever page size Jira actually served.
            start = page.total - len(page.values)
            response = self._request(
                "GET", path, params={"startAt": start, "maxResults": CHANGELOG_PAGE}
            )
            page = parse_payload(ChangelogPage, response, "jira", path)
        latest = next(
            (
                (change, change_item)
                for change in reversed(page.values)
                for change_item in reversed(change.items)
                if "assignee" in (change_item.field_id, change_item.field)
                and change_item.to == self.bot_account_id
            ),
            None,
        )
        if latest is None:
            raise SourceError(
                f"jira: the changelog of {item.id} does not show the claim's assignment"
            )
        change, change_item = latest
        if change.author is None or change.author.account_id != self.bot_account_id:
            return False
        previous = change_item.from_
        if not previous or previous == self.bot_account_id:
            return False

        log.warning("claim overwrote an assignee", extra={"item": item.id, "assignee": previous})
        assignee = self._issue(item.id).fields.assignee
        if assignee is not None and assignee.account_id == self.bot_account_id:
            self._request("PUT", f"{ISSUE_PATH}/{item.id}/assignee", json={"accountId": previous})
        return True

    def _claim_by_label(self, item: WorkItem) -> bool:
        if self.claim_label in self._issue(item.id).fields.labels:
            return False

        self._request(
            "PUT",
            f"{ISSUE_PATH}/{item.id}",
            json={"update": {"labels": [{"add": self.claim_label}]}},
        )

        return self.claim_label in self._issue(item.id).fields.labels

    def _handed_off(self, item: WorkItem) -> bool:
        if not self.handoff_label:
            return False
        return self.handoff_label in self._issue(item.id).fields.labels

    def _claim_by_handoff(self, item: WorkItem) -> bool:
        """Consume the handoff label and take the track's claim in its place.

        One `PUT` removes the handoff label and, under a label claim, adds the
        claim label, so the issue is never left with neither. A claim label
        already present does not refuse: the handoff is the newer instruction.
        Under assign the label is consumed first and the assignee claim runs
        as usual, so a ticket another user holds still refuses, and is not
        offered again.
        """
        edits: list[dict[str, str]] = [{"remove": str(self.handoff_label)}]
        if self.claim_policy == "label":
            edits.append({"add": str(self.claim_label)})
        self._request("PUT", f"{ISSUE_PATH}/{item.id}", json={"update": {"labels": edits}})

        labels = self._issue(item.id).fields.labels
        if self.handoff_label in labels:
            return False
        match self.claim_policy:
            case "label":
                return self.claim_label in labels
            case "assign":
                return self._assign(item)
            case _:
                return True

    def _apply_transition(self, item: WorkItem) -> None:
        """Move the claimed issue out of the queued status. Best-effort, like
        the other lifecycle writes: the claim already stands, and a stale
        status is the lesser bug than an assigned item left unworked."""
        self._transition(item, str(self.claim_transition), "claim transition")

    def _transition(self, item: WorkItem, target: str, what: str) -> None:
        """Apply the transition named `target`, or the one landing in the
        status named `target` — a track may spell either. Best-effort."""
        path = f"{ISSUE_PATH}/{item.id}/transitions"
        try:
            response = self._request("GET", path)
            available = parse_payload(TransitionList, response, "jira", path).transitions
            match = next((t for t in available if t.reaches(target)), None)
            if match is None:
                log.warning(f"{what} not available", extra={"item": item.id, "transition": target})
                return
            self._request("POST", path, json={"transition": {"id": match.id}})
        except SourceError as exc:
            log.warning(f"{what} failed", extra={"item": item.id, "error": str(exc)})
            return
        log.info("item transitioned", extra={"item": item.id, "transition": target})

    def claim_prognosis(self, item: WorkItem) -> ClaimPrognosis:
        """The `GET` half of `claim`, with the write that follows it left off.

        Consistent with each strategy: under assign the bot already holding
        the issue is a claim that would proceed; under label a present claim
        label refuses, whoever put it there, unless the issue carries the
        handoff label, which overrides it; under none nothing is held.
        """
        fields = self._issue(item.id).fields
        handed_off = bool(self.handoff_label) and self.handoff_label in fields.labels
        match self.claim_policy:
            case "none":
                return ClaimPrognosis(would_claim=True, holder="")
            case "label" if self.claim_label in fields.labels and not handed_off:
                return ClaimPrognosis(would_claim=False, holder=f"label:{self.claim_label}")
            case "label":
                return ClaimPrognosis(would_claim=True, holder="")
        assignee = fields.assignee
        if assignee is None:
            return ClaimPrognosis(would_claim=True, holder="")
        if assignee.account_id == self.bot_account_id:
            return ClaimPrognosis(would_claim=True, holder=self.bot_account_id)
        # An assignee with no accountId still holds the issue, and `holder=""`
        # is reserved for nobody holding it.
        return ClaimPrognosis(would_claim=False, holder=assignee.account_id or "unknown")

    def claimed(self, q: str) -> list[WorkItem]:
        """The bot's own issues: the track query with its exclusion inverted.

        Which clause gets inverted follows the claim policy — the emptiness
        clause under assign, the negated claim label under label. Routed
        through `query`, so this is the same single `POST /rest/api/3/search/jql`
        a dispatch makes. Under `claim = "none"` the bot never holds anything,
        so the answer is an empty list, without a search that would imply
        otherwise.

        A track with a `claim_transition` is refused: a confirmed claim moves
        the issue out of the status the query reads, so the inverted query
        finds only issues reopened upstream — which the queue already offers
        back — and none of the held ones. The transition names a move, not a
        destination status, so there is no query to swap in.
        """
        if self.claim_policy == "none":
            return []
        if self.claim_transition:
            raise SourceError(
                "jira: cannot count in-flight issues on a track with claim_transition"
                f" {self.claim_transition!r}: a claimed issue leaves the status the track"
                " query reads",
                fix="Count held issues in Jira directly, or drop claim_transition from the"
                " track to count them here.",
            )
        if self.claim_policy == "label":
            inverted = claimed_label_jql(q, str(self.claim_label))
        else:
            inverted = claimed_jql(q, self.bot_account_id)
        return self.query(without_handoffs(inverted, self.handoff_label))

    def annotate(self, item: WorkItem, comment: str) -> None:
        """Comment on the issue. Best-effort per the contract: log, never raise."""
        try:
            self._request(
                "POST",
                f"{ISSUE_PATH}/{item.id}/comment",
                json={"body": adf_document(comment)},
            )
        except SourceError as exc:
            log.warning("annotate failed", extra={"item": item.id, "error": str(exc)})
            return
        log.info("item annotated", extra={"item": item.id})

    def block(self, item: WorkItem) -> None:
        """Move the item where the query stops matching it.

        With `blocked_transition` set, that is a status transition — the
        query's own `status =` clause excludes it, and humans find the item
        in the workflow state they already watch. Otherwise the exclusion
        label, `tina-blocked` unless the track overrides it: Jira's label add
        is a set add, so an already-blocked issue is a no-op rather than an
        error. Best-effort either way, like `annotate`.
        """
        if self.blocked_transition:
            self._transition(item, self.blocked_transition, "block transition")
            return
        try:
            self._request(
                "PUT",
                f"{ISSUE_PATH}/{item.id}",
                json={"update": {"labels": [{"add": self.blocked_label}]}},
            )
        except SourceError as exc:
            log.warning("block failed", extra={"item": item.id, "error": str(exc)})
            return
        log.info("item blocked", extra={"item": item.id, "label": self.blocked_label})

    def _issue(self, item_id: str) -> Issue:
        path = f"{ISSUE_PATH}/{item_id}"
        response = self._request("GET", path, params={"fields": ",".join(FIELDS)})
        return parse_payload(Issue, response, "jira", path)

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self.base_url}{path}"
        try:
            response = send_with_retry(
                lambda: self.client.request(method, url, **kwargs),
                RETRY_RULES,
                self._sleep,
                "jira",
                f"{method} {path}",
            )
        except httpx.HTTPError as exc:
            raise SourceError(f"jira: {method} {path} failed: {exc}") from exc
        if response.status_code >= 400:
            raise SourceError(
                f"jira: {method} {path} returned {response.status_code}: {response.text[:400]}"
            )
        return response

    def _to_item(self, issue: Issue) -> WorkItem:
        key = issue.identifier
        return WorkItem(
            id=key,
            source=self.name,
            title=issue.fields.summary,
            description=render_adf(issue.fields.description),
            url=f"{self.base_url}/browse/{key}",
            raw=issue.raw,
        )


def claimed_jql(q: str, account_id: str) -> str:
    """Swap the empty-assignee clause for the bot, leaving the rest of `q` alone.

    A predicate is substituted for a predicate, so the surrounding `AND`s are
    preserved by construction and no clause can be left dangling — that is what
    keeps the two counts two halves of one question: project, status, and every
    other filter still apply to the in-flight count.

    Known limitation, accepted: a quoted literal containing the phrase —
    `summary ~ "assignee is empty"` — is rewritten too. JQL has no cheap way to
    skip string literals without a tokenizer, and a track whose text search
    contains that exact phrase is not a case worth a parser.
    """
    rewritten, swapped = EMPTY_ASSIGNEE.subn(f'assignee = "{account_id}"', q)
    if not swapped:
        raise SourceError(
            f"jira: the track query has no empty-assignee clause to invert: {q!r}",
            fix="Add `AND assignee IS EMPTY` to the track query so dispatch skips claimed issues.",
        )
    return rewritten


def claimed_label_jql(q: str, label: str) -> str:
    """Swap the negated claim-label clause for its positive, the rest untouched.

    Two shapes are recognized, case-insensitively and with or without quotes:
    the bare `labels != "x"`, and the compound
    `(labels IS EMPTY OR labels != "x")` in either order — the compound is the
    correct exclusion, since JQL's `!=` does not match issues with no labels
    at all. Both invert to `labels = "x"`. The value must end where the label
    does, so a claim label never matches the front of a longer one such as
    the blocked label.
    """
    quoted = rf'(?:"{re.escape(label)}"|{re.escape(label)}(?=[\s)]|$))'
    not_labeled = rf"labels\s*!=\s*{quoted}"
    empty = r"labels\s+IS\s+EMPTY"
    clause = re.compile(
        rf"\(\s*(?:{empty}\s+OR\s+{not_labeled}|{not_labeled}\s+OR\s+{empty})\s*\)|{not_labeled}",
        re.IGNORECASE,
    )
    rewritten, swapped = clause.subn(f'labels = "{label}"', q)
    if not swapped:
        raise SourceError(
            f"jira: the track query has no negated claim label to invert: {q!r}",
            fix=f'Add `AND (labels IS EMPTY OR labels != "{label}")` to the track query'
            " so dispatch skips claimed issues.",
        )
    return rewritten


def without_handoffs(q: str, label: str | None) -> str:
    """`q` minus issues still carrying the handoff label.

    The claim consumes the label, so an issue that still has it is queued,
    not held: the handoff branch of an inverted query would otherwise count
    it as in flight. The ORDER BY, if any, stays at the end.
    """
    if not label:
        return q
    match = ORDER_BY.search(q)
    predicate = q[: match.start()] if match else q
    order = match.group(0) if match else ""
    return f'({predicate.strip()}) AND (labels IS EMPTY OR labels != "{label}")' + order


def adf_document(text: str) -> dict[str, Any]:
    """Wrap plain text in the minimal Atlassian Document Format envelope.

    One paragraph per line — the write-side counterpart of `render_adf`. An
    empty line becomes an empty paragraph, because a text node with empty
    text is invalid ADF.
    """
    lines = text.splitlines() or [""]
    return {"type": "doc", "version": 1, "content": [_paragraph(line) for line in lines]}


def _paragraph(line: str) -> dict[str, Any]:
    if not line:
        return {"type": "paragraph"}
    return {"type": "paragraph", "content": [{"type": "text", "text": line}]}


def render_adf(node: Any) -> str:
    """Flatten an Atlassian Document Format tree to plain text.

    v3 returns rich documents; the agent only needs the prose. Unknown node
    types are traversed rather than dropped.
    """
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(render_adf(child) for child in node)
    if not isinstance(node, dict):
        return str(node)

    node_type = node.get("type")
    if node_type == "text":
        return str(node.get("text", ""))
    if node_type == "hardBreak":
        return "\n"

    body = render_adf(node.get("content"))
    if node_type in {"paragraph", "heading", "listItem", "codeBlock", "blockquote"}:
        return body + "\n"
    return body
