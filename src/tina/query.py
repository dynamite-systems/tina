"""Structured query inputs: build a tracker query from validated parts.

Most tracks are one query shape where a list changes — a project plus the set
of opted-in teams, a repo plus a label set. Onboarding a team should be adding
one string to an array, in a PR a non-author can review, without anyone
editing a JQL expression. The builders here own the invariants every track
would otherwise re-type into every query string: open, unassigned, not
blocked, not claimed, stable sort order. `query` on the track stays the full
override for anything that does not fit, and `jira_scope` narrows such a
query by the same `filters` without imposing those invariants.

Every value interpolated here — `query` and `extra` aside, the deliberate raw
escape hatches — has been validated by the config model (charset, shape)
before it arrives, so the builders concatenate without escaping. They are
pure string functions, imported by `tina.config` — nothing here touches a
tracker.
"""

from __future__ import annotations

import re

#: A trailing ORDER BY. It cannot sit inside a parenthesized predicate, so it
#: is split off before a query is wrapped and narrowed.
ORDER_BY = re.compile(r"\s+ORDER\s+BY\s+.*$", re.IGNORECASE | re.DOTALL)

#: The status a Jira track reads from when it sets none. A workflow label the
#: tracker owns, not Tina, so it is a config knob rather than a constant.
DEFAULT_JIRA_STATUS = "Open"


def jira_query(
    project: str,
    status: str | None,
    filters: dict[str, list[str]],
    extra: str | None,
    *,
    claim_policy: str,
    claim_label: str | None,
    claim_transition: str | None,
    blocked_label: str | None,
) -> str:
    """JQL for one project's open, unassigned, unblocked items, oldest first.

    `filters` becomes one `"Field" in ("a", "b")` clause per field — the
    field name is quoted, so custom fields with spaces work. Under `claim =
    "assign"` with a transition, items the bot holds that are still in the
    queued status are offered back: the transition, not the assignee, is what
    excludes an item, so a bot-held item still queued was reopened upstream
    and belongs in the queue again. The blocked and claim labels are each
    excluded by their own `(labels IS EMPTY OR labels != "x")` clause: the
    guard because JQL's `!=` does not match issues that have no labels at all,
    and one clause per label so `claimed_label_jql` can invert the claim label
    alone, leaving the blocked exclusion in place.
    """
    clauses = [f"project = {project}", f'status = "{status or DEFAULT_JIRA_STATUS}"']
    clauses += _filter_clauses(filters)
    if claim_policy == "assign" and claim_transition:
        clauses.append("(assignee IS EMPTY OR assignee = currentUser())")
    else:
        clauses.append("assignee IS EMPTY")
    for label in (blocked_label, claim_label):
        if label:
            clauses.append(f'(labels IS EMPTY OR labels != "{label}")')
    if extra:
        clauses.append(f"({extra})")
    return " AND ".join(clauses) + " ORDER BY created ASC"


def jira_scope(query: str, filters: dict[str, list[str]]) -> str:
    """A full JQL query narrowed by `filters`, its own predicates untouched.

    The query is parenthesized so a top-level `OR` in it cannot swallow the
    filter clauses, and its trailing ORDER BY, if any, is kept at the end.
    None of `jira_query`'s invariants are added: a track that writes `query`
    owns status, assignee, and sort order.
    """
    match = ORDER_BY.search(query)
    predicate = query[: match.start()] if match else query
    order = match.group(0) if match else ""
    return " AND ".join([f"({predicate.strip()})", *_filter_clauses(filters)]) + order


def jira_handoff(query: str, label: str, project: str | None) -> str:
    """A Jira track's query with its handoff branch ORed on (ADR-020).

    The branch selects any not-done issue carrying the handoff label, in the
    track's project when it names one, whatever the rest of the query says:
    status, filters, assignee, and the claim and blocked markers are all left
    out. The track's own query is parenthesized so its top-level `AND`s stay
    its own, and its trailing ORDER BY, if any, is kept at the end.
    """
    match = ORDER_BY.search(query)
    predicate = query[: match.start()] if match else query
    order = match.group(0) if match else ""
    branch = [f"project = {project}"] if project else []
    branch += [f'labels = "{label}"', "statusCategory != Done"]
    return f"({predicate.strip()}) OR ({' AND '.join(branch)})" + order


def _filter_clauses(filters: dict[str, list[str]]) -> list[str]:
    clauses = []
    for field, values in filters.items():
        quoted = ", ".join(f'"{value}"' for value in values)
        clauses.append(f'"{field}" in ({quoted})')
    return clauses


def github_query(
    repo: str,
    labels: list[str],
    *,
    claim_label: str | None,
    blocked_label: str | None,
) -> str:
    """Issue search for one repo's open, unassigned, unblocked issues.

    Every required label is its own `label:` qualifier (GitHub ANDs them); the
    blocked label and, under `claim = "label"`, the claim label are excluded.
    Values are quoted so labels with spaces survive tokenization — the same
    quoted form `claimed_label_search` and the eligibility re-check read.
    """
    parts = [f"repo:{repo}", "is:issue", "is:open", "no:assignee"]
    parts += [f'label:"{label}"' for label in labels]
    parts += [f'-label:"{label}"' for label in (blocked_label, claim_label) if label]
    return " ".join(parts)
