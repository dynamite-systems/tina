from __future__ import annotations

import json
import logging
import sys
from typing import Any

import httpx
import pytest

from tina.credentials import CredentialError
from tina.models import WorkItem
from tina.query import github_query
from tina.sources.base import SourceError, is_truncated
from tina.sources.github import NO_ASSIGNEE, GitHubSource

REPO = "acme/api"
BOT = "acme-tina[bot]"


@pytest.fixture
def item() -> WorkItem:
    return WorkItem(id="acme/api#42", source="github", title="crash on startup")


def issue(
    number: int = 42,
    assignees: list[str] | None = None,
    labels: list[str] | None = None,
    state: str = "open",
    repo: str = REPO,
    milestone: str | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": "crash on startup",
        "body": "stack trace follows",
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "assignees": [{"login": login} for login in assignees or []],
        "labels": [{"name": name} for name in labels or []],
        "state": state,
        "milestone": {"title": milestone} if milestone else None,
    }


def source(handler, bot_login: str | None = BOT, **kwargs: Any) -> GitHubSource:
    return GitHubSource(
        repo=REPO,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        bot_login=bot_login,
        **kwargs,
    )


def test_query_returns_normalized_items() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["q"] = request.url.params["q"]
        return httpx.Response(200, json={"items": [issue(), issue(43)]})

    items = source(handler).query("repo:acme/api is:open")

    assert seen["path"] == "/search/issues"
    assert seen["q"] == "repo:acme/api is:open"
    assert [i.id for i in items] == ["acme/api#42", "acme/api#43"]
    assert str(items[0].url) == f"https://github.com/{REPO}/issues/42"
    assert items[0].description == "stack trace follows"


def search_pages(total: int, per_page: int = 100):
    """A search handler serving `total` issues a page at a time, as GitHub does:
    `total_count`, and a `Link: rel="next"` header on every page but the last."""
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        pages.append(page)
        start = (page - 1) * per_page
        numbers = range(start + 1, min(start + per_page, total) + 1)
        headers = {}
        if start + per_page < total:
            headers["Link"] = f'<https://api.github.com/search/issues?page={page + 1}>; rel="next"'
        return httpx.Response(
            200,
            headers=headers,
            json={"total_count": total, "items": [issue(n) for n in numbers]},
        )

    return handler, pages


def test_query_follows_the_next_page() -> None:
    """101 matches are two pages; stopping after the first undercounts by one."""
    handler, pages = search_pages(101)

    items = source(handler).query("repo:acme/api is:open")

    assert pages == [1, 2]
    assert len(items) == 101
    assert items[-1].id == "acme/api#101"
    assert is_truncated(items) is False


def test_query_stops_at_the_search_api_ceiling_and_says_so() -> None:
    """GitHub search serves at most 1000 results; past that the count is a floor."""
    handler, pages = search_pages(1500)

    items = source(handler).query("repo:acme/api is:open")

    assert pages == list(range(1, 11))
    assert len(items) == 1000
    assert is_truncated(items) is True


def test_an_incomplete_search_is_a_floor() -> None:
    """GitHub marks a search that timed out; its count is not exact."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"total_count": 0, "incomplete_results": True, "items": []})

    assert is_truncated(source(handler).query("repo:acme/api is:open")) is True


def test_an_item_that_shifts_onto_the_next_page_is_counted_once() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "1":
            link = '<https://api.github.com/search/issues?page=2>; rel="next"'
            return httpx.Response(
                200, headers={"Link": link}, json={"total_count": 3, "items": [issue(1), issue(2)]}
            )
        return httpx.Response(200, json={"total_count": 3, "items": [issue(2), issue(3)]})

    items = source(handler).query("repo:acme/api is:open")

    assert [item.id for item in items] == ["acme/api#1", "acme/api#2", "acme/api#3"]


def test_claim_succeeds_when_bot_is_sole_assignee(item: WorkItem) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(201, json=issue(assignees=[BOT]))
        return httpx.Response(200, json=issue(assignees=[BOT]))

    assert source(handler).claim(item) is True
    assert calls == [
        ("POST", f"/repos/{REPO}/issues/42/assignees"),
        ("GET", f"/repos/{REPO}/issues/42"),
    ]


def test_claim_fails_when_someone_else_is_co_assigned(item: WorkItem) -> None:
    """Assignment is an idempotent add, so a co-assignee means we lost the race."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={})
        return httpx.Response(200, json=issue(assignees=["someone-else", BOT]))

    assert source(handler).claim(item) is False


def test_claim_fails_when_the_add_did_not_land(item: WorkItem) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={})
        return httpx.Response(200, json=issue(assignees=[]))

    assert source(handler).claim(item) is False


def test_claim_prognosis_reports_the_holder_without_writing(item: WorkItem) -> None:
    """Unlike Jira, the bot already holding it alone is a claim that would succeed."""
    calls: list[str] = []

    def responder(assignees: list[str]):
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            assert request.method == "GET", "claim_prognosis must never write"
            return httpx.Response(200, json=issue(assignees=assignees))

        return handler

    free = source(responder([])).claim_prognosis(item)
    ours = source(responder([BOT])).claim_prognosis(item)
    theirs = source(responder(["alice", "bob"])).claim_prognosis(item)

    assert (free.would_claim, free.holder) == (True, "")
    assert (ours.would_claim, ours.holder) == (True, BOT)
    assert (theirs.would_claim, theirs.holder) == (False, "alice, bob")
    assert calls == ["GET", "GET", "GET"], "one read each, and nothing else"


def test_bot_login_is_looked_up_when_unset(item: WorkItem) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": BOT})
        if request.method == "POST":
            return httpx.Response(201, json={})
        return httpx.Response(200, json=issue(assignees=[BOT]))

    assert source(handler, bot_login=None).claim(item) is True
    assert "/user" in paths


@pytest.mark.parametrize("item_id", ["42", "#42", "acme/api#42"])
def test_item_ids_are_accepted_in_several_shapes(item_id: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/repos/{REPO}/issues/42"
        return httpx.Response(200, json=issue())

    assert source(handler).get(item_id).id == "acme/api#42"


# --- repository identity: an id never silently changes repo (#79) -----------

FOREIGN_ID = "other/repo#42"


def refuse_http(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"no request may be sent: {request.method} {request.url.path}")


def test_a_matching_qualified_id_is_case_insensitive() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=issue())

    assert source(handler).get("ACME/Api#42").id == "acme/api#42"


@pytest.mark.parametrize(
    "call",
    [
        lambda github: github.get(FOREIGN_ID),
        lambda github: github.matches(FOREIGN_ID, "repo:acme/api is:open"),
        lambda github: github.claim(WorkItem(id=FOREIGN_ID, source="github")),
        lambda github: github.claim_prognosis(WorkItem(id=FOREIGN_ID, source="github")),
    ],
)
def test_a_foreign_qualified_id_is_refused_before_any_request(call) -> None:
    """`other/repo#42` is not `acme/api#42`; it must not read or claim it."""
    with pytest.raises(SourceError, match="other/repo#42.*acme/api"):
        call(source(refuse_http))


def test_a_foreign_qualified_id_is_refused_by_a_label_claim() -> None:
    github = source(refuse_http, claim_policy="label", claim_label="bot-claimed")
    with pytest.raises(SourceError, match="other/repo"):
        github.claim(WorkItem(id=FOREIGN_ID, source="github"))


def test_write_back_to_a_foreign_qualified_id_sends_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Best-effort write-back still logs rather than raises, but writes nowhere."""
    foreign = WorkItem(id=FOREIGN_ID, source="github")
    github = source(refuse_http)

    with caplog.at_level(logging.WARNING):
        github.annotate(foreign, "run ended failed")
        github.block(foreign)

    messages = [record.message for record in caplog.records]
    assert "annotate failed" in messages
    assert "block failed" in messages


def test_a_foreign_search_result_is_refused() -> None:
    """A result from another repo must not be relabelled as this repo's issue."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"items": [issue(), issue(repo="other/repo")]})

    with pytest.raises(SourceError, match="other/repo"):
        source(handler).query("is:open no:assignee")

    assert calls == ["/search/issues"], "nothing past the search itself"


def test_a_search_result_without_its_repository_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = issue()
        del payload["repository_url"]
        return httpx.Response(200, json={"items": [payload]})

    with pytest.raises(SourceError, match="repository"):
        source(handler).query("repo:acme/api is:open")


def test_a_search_result_names_its_repository_case_insensitively() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [issue(repo="Acme/API")]})

    assert [i.id for i in source(handler).query("repo:acme/api")] == ["acme/api#42"]


def test_an_owner_named_repos_is_read_from_the_repository_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [issue(repo="repos/widget")]})

    github = GitHubSource(
        repo="repos/widget", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert [i.id for i in github.query("repo:repos/widget")] == ["repos/widget#42"]


def test_a_github_enterprise_repository_url_is_understood() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = issue()
        payload["repository_url"] = f"https://ghe.example/api/v3/repos/{REPO}"
        return httpx.Response(200, json={"items": [payload]})

    github = source(handler, api_base="https://ghe.example/api/v3")
    assert [i.id for i in github.query("repo:acme/api")] == ["acme/api#42"]


def test_repo_is_required() -> None:
    with pytest.raises(SourceError, match="repo"):
        GitHubSource(repo="", client=httpx.Client())


def test_http_error_is_a_source_error(item: WorkItem) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    with pytest.raises(SourceError, match="404"):
        source(handler).get("42")


# --- transient retry: the failures that look like an empty backlog -----------

SECONDARY = "You have exceeded a secondary rate limit. Please wait a few minutes."


def test_a_secondary_rate_limit_is_retried_once_after_the_documented_wait() -> None:
    responses = iter([httpx.Response(403, text=SECONDARY)])

    def handler(request: httpx.Request) -> httpx.Response:
        return next(responses, httpx.Response(200, json={"items": [issue()]}))

    waits: list[float] = []
    items = source(handler, sleep=waits.append).query("repo:acme/api no:assignee")

    assert [i.id for i in items] == ["acme/api#42"]
    assert waits == [60.0]


def test_a_second_secondary_rate_limit_raises_with_the_original_message() -> None:
    """One retry, never a hammer — the second refusal is loud."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text=SECONDARY)

    waits: list[float] = []
    with pytest.raises(SourceError, match="403.*secondary rate limit"):
        source(handler, sleep=waits.append).query("repo:acme/api no:assignee")

    assert waits == [60.0]


def test_gateway_errors_are_retried_on_a_short_ladder() -> None:
    responses = iter([httpx.Response(502), httpx.Response(503)])

    def handler(request: httpx.Request) -> httpx.Response:
        return next(responses, httpx.Response(200, json=issue()))

    waits: list[float] = []
    assert source(handler, sleep=waits.append).get("42").id == "acme/api#42"
    assert waits == [2.0, 8.0]


def test_a_persistent_gateway_error_raises_after_the_ladder() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream connect error")

    waits: list[float] = []
    with pytest.raises(SourceError, match="503: upstream connect error"):
        source(handler, sleep=waits.append).get("42")

    assert waits == [2.0, 8.0]


def test_an_ordinary_403_is_not_retried() -> None:
    """Only the documented marker means the rate limit; a plain 403 is permanent."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Resource not accessible by integration")

    waits: list[float] = []
    with pytest.raises(SourceError, match="403"):
        source(handler, sleep=waits.append).get("42")

    assert waits == []


def test_other_4xx_are_never_retried() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    waits: list[float] = []
    with pytest.raises(SourceError, match="404"):
        source(handler, sleep=waits.append).get("42")

    assert waits == []


def test_an_issue_without_a_number_is_a_source_error() -> None:
    """Nothing can be claimed or linked without one."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"title": "no number here"})

    with pytest.raises(SourceError, match="unexpected response"):
        source(handler).get("42")


def test_a_missing_html_url_becomes_none_not_empty_string() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = issue()
        del payload["html_url"]
        return httpx.Response(200, json=payload)

    assert source(handler).get("42").url is None


def test_claimed_swaps_the_no_assignee_qualifier_in_place() -> None:
    """Other qualifiers unmoved — including a label that merely contains the text."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["q"])
        return httpx.Response(200, json={"items": [issue(), issue(43)]})

    cases = [
        # the README's example query
        (
            "repo:acme/api is:issue is:open no:assignee label:bug",
            f"repo:acme/api is:issue is:open assignee:{BOT} label:bug",
        ),
        # a label whose value is the qualifier's own text is a different token
        (
            'repo:acme/api no:assignee label:"no:assignee"',
            f'repo:acme/api assignee:{BOT} label:"no:assignee"',
        ),
        ("no:assignee", f"assignee:{BOT}"),
        ("repo:acme/api NO:ASSIGNEE is:open", f"repo:acme/api assignee:{BOT} is:open"),
    ]
    items_returned = [source(handler).claimed(q) for q, _ in cases]

    assert sent == [expected for _, expected in cases]
    assert [i.id for i in items_returned[0]] == ["acme/api#42", "acme/api#43"]
    assert str(items_returned[0][0].url) == f"https://github.com/{REPO}/issues/42"


def test_claimed_issues_gets_only() -> None:
    """Search is a read. Any other method here would break the read-only contract."""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        assert request.method == "GET", "claimed() must never write"
        return httpx.Response(200, json={"items": [issue()]})

    source(handler).claimed("repo:acme/api is:open no:assignee")

    assert calls == [("GET", "/search/issues")]


def test_a_query_with_no_no_assignee_qualifier_is_a_source_error() -> None:
    """A literal containing the text is not the qualifier, and neither is a negated one."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("the query is rejected before any request is made")

    for q in (
        "repo:acme/api is:open label:bug",
        'repo:acme/api is:open label:"no:assignee"',
        "repo:acme/api is:open -no:assignee",
    ):
        with pytest.raises(SourceError) as caught:
            source(handler).claimed(q)
        assert q in str(caught.value)
        assert NO_ASSIGNEE in caught.value.fix


# --- claim policies: label claims for App tokens that cannot assign (ADR-014) -


def label_source(handler) -> GitHubSource:
    return source(handler, claim_policy="label", claim_label="bot-claimed")


def test_a_label_claim_adds_the_label_then_confirms(item: WorkItem) -> None:
    state: dict[str, list[str]] = {"labels": []}
    calls: list[tuple[str, str]] = []
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            seen["body"] = json.loads(request.content)
            state["labels"] = ["bot-claimed"]
            return httpx.Response(200, json=[{"name": "bot-claimed"}])
        return httpx.Response(200, json=issue(labels=state["labels"]))

    assert label_source(handler).claim(item) is True
    assert calls == [
        ("GET", f"/repos/{REPO}/issues/42"),
        ("POST", f"/repos/{REPO}/issues/42/labels"),
        ("GET", f"/repos/{REPO}/issues/42"),
    ]
    assert seen["body"] == {"labels": ["bot-claimed"]}


def test_a_label_claim_refuses_an_already_labeled_issue(item: WorkItem) -> None:
    """The label carries no identity, so present always means someone else holds it."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, json=issue(labels=["bot-claimed"]))

    assert label_source(handler).claim(item) is False
    assert calls == ["GET"], "a labeled issue is never written to"


def test_a_label_claim_fails_when_the_write_did_not_stick(item: WorkItem) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=issue(labels=[]))

    assert label_source(handler).claim(item) is False


def test_claim_prognosis_under_a_label_claim(item: WorkItem) -> None:
    def held(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "claim_prognosis must never write"
        return httpx.Response(200, json=issue(labels=["bot-claimed", "bug"]))

    def free(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "claim_prognosis must never write"
        return httpx.Response(200, json=issue(labels=["bug"]))

    taken = label_source(held).claim_prognosis(item)
    unheld = label_source(free).claim_prognosis(item)

    assert (taken.would_claim, taken.holder) == (False, "label:bot-claimed")
    assert (unheld.would_claim, unheld.holder) == (True, "")


def test_claimed_under_a_label_claim_inverts_the_negated_label_token() -> None:
    """`-label:x` becomes `label:x`; every other qualifier stays put."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["q"])
        return httpx.Response(200, json={"items": [issue()]})

    cases = [
        (
            "repo:acme/api is:issue is:open -label:bot-claimed label:bug",
            "repo:acme/api is:issue is:open label:bot-claimed label:bug",
        ),
        ('repo:acme/api -label:"bot-claimed"', "repo:acme/api label:bot-claimed"),
        ("-LABEL:BOT-CLAIMED", "label:bot-claimed"),
    ]
    for q, _ in cases:
        label_source(handler).claimed(q)

    assert sent == [expected for _, expected in cases]


def test_claimed_round_trips_a_built_query_with_a_spaced_claim_label() -> None:
    """The builder quotes `-label:"in progress"`; the inversion keeps it one token.

    The positive qualifier is quoted too, or search would read `label:in` and a
    free-text `progress`. Required labels and the blocked exclusion are kept.
    """
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["q"])
        return httpx.Response(200, json={"items": [issue()]})

    for claim_label, positive in (("in progress", 'label:"in progress"'), ("wip", "label:wip")):
        q = github_query(
            REPO, ["needs triage", "bug"], claim_label=claim_label, blocked_label="tina blocked"
        )
        source(handler, claim_policy="label", claim_label=claim_label).claimed(q)
        assert sent.pop() == (
            f'repo:{REPO} is:issue is:open no:assignee label:"needs triage" label:"bug" '
            f'-label:"tina blocked" {positive}'
        )


def test_a_query_with_no_negated_claim_label_is_a_source_error() -> None:
    """A different label's negation is not the claim label's."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("the query is rejected before any request is made")

    for q in ("repo:acme/api is:open", "repo:acme/api -label:other-label"):
        with pytest.raises(SourceError) as caught:
            label_source(handler).claimed(q)
        assert q in str(caught.value)
        assert "-label:bot-claimed" in caught.value.fix


def test_claimed_under_claim_none_is_empty_without_a_search() -> None:
    """The bot never holds anything, and asking the tracker would imply it could."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("claim = 'none' has no claims to count")

    assert source(handler, claim_policy="none").claimed("repo:acme/api is:open") == []


# --- matches: the query's structured qualifiers, re-checked in code ----------

MATCHES_QUERY = "repo:acme/api is:issue is:open no:assignee label:bug -label:tina-blocked"


def matching_source(payload: dict[str, Any]) -> GitHubSource:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "matches must never write"
        assert request.url.path == f"/repos/{REPO}/issues/42", "one fetch, no search"
        return httpx.Response(200, json=payload)

    return source(handler)


def test_a_still_eligible_issue_matches() -> None:
    payload = issue(labels=["bug"], state="open")

    assert matching_source(payload).matches("42", MATCHES_QUERY) is True


def test_a_closed_issue_no_longer_matches() -> None:
    payload = issue(labels=["bug"], state="closed")

    assert matching_source(payload).matches("42", MATCHES_QUERY) is False


def test_an_assigned_issue_no_longer_matches() -> None:
    payload = issue(assignees=["alice"], labels=["bug"])

    assert matching_source(payload).matches("42", MATCHES_QUERY) is False


def test_an_issue_without_the_required_label_no_longer_matches() -> None:
    assert matching_source(issue(labels=[])).matches("42", MATCHES_QUERY) is False


def test_an_issue_carrying_a_negated_label_no_longer_matches() -> None:
    """The blocked or claim label arrived between dispatch and worker start."""
    payload = issue(labels=["bug", "tina-blocked"])

    assert matching_source(payload).matches("42", MATCHES_QUERY) is False


def test_matches_reads_quoted_label_tokens() -> None:
    payload = issue(labels=["bug"])

    assert matching_source(payload).matches("42", 'is:open label:"bug"') is True
    assert matching_source(payload).matches("42", 'is:open -label:"bug"') is False


def test_unstructured_qualifiers_are_the_dispatch_querys_job() -> None:
    """repo: and is:issue were true at dispatch and cannot silently change."""
    payload = issue(labels=["bug"])

    assert matching_source(payload).matches("42", "repo:acme/api is:issue label:bug") is True


def test_a_milestone_change_no_longer_matches() -> None:
    """Moved off the queried milestone between dispatch and worker start."""
    q = "repo:acme/api is:open milestone:v1"

    assert matching_source(issue(milestone="v1")).matches("42", q) is True
    assert matching_source(issue(milestone="v2")).matches("42", q) is False
    assert matching_source(issue()).matches("42", q) is False


def test_matches_reads_negated_quoted_and_absent_milestones() -> None:
    assert matching_source(issue(milestone="Q3 2026")).matches("42", 'milestone:"q3 2026"') is True
    assert matching_source(issue(milestone="v1")).matches("42", "-milestone:v1") is False
    assert matching_source(issue(milestone="v2")).matches("42", "-milestone:v1") is True
    assert matching_source(issue()).matches("42", "no:milestone") is True
    assert matching_source(issue(milestone="v1")).matches("42", "no:milestone") is False


@pytest.mark.parametrize(
    "q",
    [
        "repo:acme/api is:open assignee:alice",
        "repo:acme/api is:open comments:>5",
        "repo:acme/api is:open updated:>2026-01-01",
        "repo:acme/api is:open label:bug OR label:fix",
        "repo:acme/api is:open label:fix OR label:bug",
        "repo:acme/api is:open crash",
        "repo:acme/api is:open repo",
    ],
)
def test_a_predicate_the_re_check_cannot_evaluate_is_rejected(q: str) -> None:
    """A mutable condition that was not checked must not pass as satisfied."""
    with pytest.raises(SourceError) as caught:
        matching_source(issue(labels=["bug"])).matches("42", q)
    assert "eligibility re-check" in str(caught.value)


# --- lifecycle write-back: annotate and block (ADR-013) ----------------------


def test_annotate_posts_an_issue_comment(item: WorkItem) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={})

    source(handler).annotate(item, "run ended failed\n\nRun logs: https://logs.example/1")

    assert (seen["method"], seen["path"]) == ("POST", f"/repos/{REPO}/issues/42/comments")
    assert seen["body"] == {"body": "run ended failed\n\nRun logs: https://logs.example/1"}


def test_annotate_failure_is_logged_and_swallowed(
    item: WorkItem, caplog: pytest.LogCaptureFixture
) -> None:
    """A reporting hiccup must not mask the failure it reports."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with caplog.at_level(logging.WARNING):
        source(handler).annotate(item, "run ended failed")

    assert any("annotate failed" in record.message for record in caplog.records)


def test_block_adds_the_exclusion_label(item: WorkItem) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=[{"name": "tina-blocked"}])

    source(handler).block(item)

    assert (seen["method"], seen["path"]) == ("POST", f"/repos/{REPO}/issues/42/labels")
    assert seen["body"] == {"labels": ["tina-blocked"]}


def test_the_exclusion_label_is_overridable(item: WorkItem) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=[])

    source(handler, blocked_label="factory-hold").block(item)

    assert seen["body"] == {"labels": ["factory-hold"]}


def test_block_is_idempotent(item: WorkItem) -> None:
    """GitHub's label add returns the full set: adding an existing label is a no-op."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, json=[{"name": "tina-blocked"}])

    github = source(handler)
    github.block(item)
    github.block(item)

    assert calls == ["POST", "POST"], "the same write twice, and no error either time"


def test_block_failure_is_logged_and_swallowed(
    item: WorkItem, caplog: pytest.LogCaptureFixture
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="no permission")

    with caplog.at_level(logging.WARNING):
        source(handler).block(item)

    assert any("block failed" in record.message for record in caplog.records)


# --- credentials and login ------------------------------------------------------


def test_gh_token_is_accepted_as_the_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghp_from_the_cli_convention")

    src = GitHubSource(repo=REPO)

    assert src.client.headers["Authorization"] == "Bearer ghp_from_the_cli_convention"


def test_github_token_wins_over_gh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "canonical")
    monkeypatch.setenv("GH_TOKEN", "alternative")

    assert GitHubSource(repo=REPO).client.headers["Authorization"] == "Bearer canonical"


def test_the_error_names_the_canonical_variable() -> None:
    with pytest.raises(SourceError, match="GITHUB_TOKEN"):
        GitHubSource(repo=REPO)


def test_login_reports_who_the_token_acts_as() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/user"
        return httpx.Response(200, json={"login": "acme-bot"})

    assert source(handler, bot_login=None).login() == "acme-bot"


# --- label lists in the re-check ------------------------------------------------


def test_a_comma_list_label_qualifier_is_any_of() -> None:
    """`label:fix,chore` is GitHub search's OR; the re-check must read it that way."""
    q = "is:open no:assignee label:triaged label:fix,refactor,chore -label:blocked"
    assert matching_source(issue(labels=["triaged", "fix"])).matches("42", q) is True
    assert matching_source(issue(labels=["triaged", "chore"])).matches("42", q) is True
    assert matching_source(issue(labels=["triaged", "docs"])).matches("42", q) is False
    assert matching_source(issue(labels=["fix"])).matches("42", q) is False, (
        "the other label: still ANDs"
    )


def test_a_negated_comma_list_excludes_any_of_them() -> None:
    q = "is:open -label:blocked,wontfix"
    assert matching_source(issue(labels=["bug"])).matches("42", q) is True
    assert matching_source(issue(labels=["wontfix"])).matches("42", q) is False
    assert matching_source(issue(labels=["blocked"])).matches("42", q) is False


def test_quoted_labels_in_a_list_are_unquoted() -> None:
    q = 'is:open label:"needs triage","good first issue"'
    assert matching_source(issue(labels=["good first issue"])).matches("42", q) is True


# --- short-lived tokens ---------------------------------------------------------


def _token_command(monkeypatch: pytest.MonkeyPatch, tokens: list[str], tmp_path) -> None:
    """A fake mint: each run hands out the next token in the list."""
    counter = tmp_path / "n"
    script = tmp_path / "mint.py"
    script.write_text(
        "import pathlib\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        "n = int(counter.read_text()) if counter.exists() else 0\n"
        "counter.write_text(str(n + 1))\n"
        f"print({tokens!r}[n])\n"
    )
    monkeypatch.setenv("GITHUB_TOKEN_COMMAND", f"{sys.executable} {script}")


def test_the_token_command_supplies_the_initial_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _token_command(monkeypatch, ["ghs_first"], tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    src = GitHubSource(repo=REPO)

    assert src.client.headers["Authorization"] == "Bearer ghs_first"


def test_a_401_re_mints_and_retries_once(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The token aged out mid-run: mint again, retry the request, carry on."""
    _token_command(monkeypatch, ["ghs_fresh"], tmp_path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers["Authorization"]
        seen.append(auth)
        if auth == "Bearer ghs_fresh":
            return httpx.Response(200, json=issue())
        return httpx.Response(401, json={"message": "Bad credentials"})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer ghs_stale"}
    )
    src = GitHubSource(repo=REPO, client=client, bot_login=BOT)

    assert src.get("42").id == "acme/api#42"
    assert seen == ["Bearer ghs_stale", "Bearer ghs_fresh"], "one retry, with the fresh token"
    assert src.client.headers["Authorization"] == "Bearer ghs_fresh", "kept for later calls"


def test_a_second_401_is_a_real_refusal(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _token_command(monkeypatch, ["ghs_fresh"], tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer ghs_stale"}
    )
    with pytest.raises(SourceError, match="401"):
        GitHubSource(repo=REPO, client=client, bot_login=BOT).get("42")


def test_without_a_token_command_a_401_is_not_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    with pytest.raises(SourceError, match="401"):
        source(handler).get("42")
    assert calls == 1


def _failing_token_command(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A mint that is broken mid-run: it exits non-zero with no token."""
    script = tmp_path / "mint.py"
    script.write_text("import sys\nsys.stderr.write('mint down')\nsys.exit(1)\n")
    monkeypatch.setenv("GITHUB_TOKEN_COMMAND", f"{sys.executable} {script}")


def _stale_source(monkeypatch: pytest.MonkeyPatch, tmp_path, seen: list[str]) -> GitHubSource:
    _failing_token_command(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        return httpx.Response(401, json={"message": "Bad credentials"})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer ghs_stale"}
    )
    return GitHubSource(repo=REPO, client=client, bot_login=BOT)


def test_a_failed_re_mint_during_write_back_is_logged_and_swallowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path, item: WorkItem, caplog: pytest.LogCaptureFixture
) -> None:
    """Write-back is best-effort: a broken mint must not stop the block (#90)."""
    seen: list[str] = []
    src = _stale_source(monkeypatch, tmp_path, seen)

    with caplog.at_level(logging.WARNING):
        src.annotate(item, "run ended failed")
        src.block(item)

    assert seen == [
        f"POST /repos/{REPO}/issues/42/comments",
        f"POST /repos/{REPO}/issues/42/labels",
    ], "the block is still attempted after the annotation fails"
    messages = [record.message for record in caplog.records]
    assert "annotate failed" in messages
    assert "block failed" in messages


def test_a_failed_re_mint_outside_write_back_stays_loud(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Only the best-effort lifecycle writes swallow it; a read still raises."""
    src = _stale_source(monkeypatch, tmp_path, [])

    with pytest.raises(CredentialError, match="produced no token"):
        src.get("42")
