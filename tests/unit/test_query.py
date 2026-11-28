from __future__ import annotations

import pytest

from tina import query


def test_jira_query_builds_the_universal_predicates_in_order() -> None:
    jql = query.jira_query(
        "VUL",
        None,
        {"Team": ["Payments", "Search"]},
        "labels not in (wontfix)",
        claim_policy="assign",
        claim_label=None,
        claim_transition=None,
        blocked_label="tina-blocked",
    )

    assert jql == (
        'project = VUL AND status = "Open" AND "Team" in ("Payments", "Search")'
        ' AND assignee IS EMPTY AND (labels IS EMPTY OR labels != "tina-blocked")'
        " AND (labels not in (wontfix)) ORDER BY created ASC"
    )


def test_jira_query_offers_back_bot_held_items_under_a_claim_transition() -> None:
    jql = query.jira_query(
        "VUL",
        "Triage",
        {},
        None,
        claim_policy="assign",
        claim_label=None,
        claim_transition="In Progress",
        blocked_label=None,
    )

    assert 'status = "Triage"' in jql
    assert "(assignee IS EMPTY OR assignee = currentUser())" in jql
    assert "labels" not in jql, "no blocked label means no label guard"


def test_jira_query_excludes_the_claim_label_under_label_claims() -> None:
    jql = query.jira_query(
        "BUGS",
        None,
        {},
        None,
        claim_policy="label",
        claim_label="bot-claimed",
        claim_transition=None,
        blocked_label="tina-blocked",
    )

    assert '(labels IS EMPTY OR labels != "tina-blocked")' in jql
    assert '(labels IS EMPTY OR labels != "bot-claimed")' in jql
    assert "currentUser" not in jql


def test_github_query_quotes_labels_and_excludes_markers() -> None:
    q = query.github_query(
        "acme/api", ["needs triage", "bug"], claim_label="bot-claimed", blocked_label="tina-blocked"
    )

    assert q == (
        'repo:acme/api is:issue is:open no:assignee label:"needs triage" label:"bug"'
        ' -label:"tina-blocked" -label:"bot-claimed"'
    )


def test_github_query_with_nothing_optional() -> None:
    q = query.github_query("acme/api", [], claim_label=None, blocked_label=None)

    assert q == "repo:acme/api is:issue is:open no:assignee"


@pytest.mark.parametrize(
    ("full", "expected"),
    [
        (
            "cf[100] is EMPTY ORDER BY updated DESC",
            '(cf[100] is EMPTY) AND "Team" in ("Payments", "Search") ORDER BY updated DESC',
        ),
        (
            "project = A OR project = B",
            '(project = A OR project = B) AND "Team" in ("Payments", "Search")',
        ),
        (
            "status = Done\norder by key",
            '(status = Done) AND "Team" in ("Payments", "Search")\norder by key',
        ),
    ],
)
def test_jira_scope_narrows_a_full_query_without_the_invariants(full: str, expected: str) -> None:
    jql = query.jira_scope(full, {"Team": ["Payments", "Search"]})

    assert jql == expected
    assert "assignee" not in jql


@pytest.mark.parametrize(
    ("own", "project", "expected"),
    [
        (
            'project = SEC AND status = "Open" AND assignee IS EMPTY ORDER BY created ASC',
            "SEC",
            '(project = SEC AND status = "Open" AND assignee IS EMPTY)'
            ' OR (project = SEC AND labels = "to-deps" AND statusCategory != Done)'
            " ORDER BY created ASC",
        ),
        (
            "project = A OR project = B",
            None,
            '(project = A OR project = B) OR (labels = "to-deps" AND statusCategory != Done)',
        ),
    ],
)
def test_jira_handoff_ors_a_label_branch_onto_the_query(
    own: str, project: str | None, expected: str
) -> None:
    assert query.jira_handoff(own, "to-deps", project) == expected
