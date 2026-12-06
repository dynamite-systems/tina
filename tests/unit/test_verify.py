from __future__ import annotations

import base64
import logging

import httpx
import pytest

from tina import verify
from tina.models import Artifact, OutcomeReport, OutcomeStatus
from tina.sources.base import SourceError


def report(status: OutcomeStatus, *urls: str) -> OutcomeReport:
    return OutcomeReport(
        outcome=status,
        artifacts=[Artifact(kind="github:pr", url=url) for url in urls],
    )


def client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200)


def test_resolved_with_reachable_artifacts_is_verified() -> None:
    result = verify.verify(report(OutcomeStatus.RESOLVED, "https://example.test/pr/1"), client(ok))

    assert result.verified is True
    assert result.effective_status is OutcomeStatus.RESOLVED


def test_a_missing_artifact_flips_the_effective_status() -> None:
    """The agent's report is preserved; only the status a human sees changes."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "https://example.test/pr/1"), client(handler)
    )

    assert result.verified is False
    assert result.outcome is OutcomeStatus.RESOLVED
    assert result.effective_status is OutcomeStatus.NEEDS_HUMAN


def test_one_bad_artifact_among_several_fails_the_check() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if request.url.path.endswith("1") else 404)

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "https://example.test/pr/1", "https://example.test/pr/2"),
        client(handler),
    )

    assert result.verified is False


def test_a_redirect_counts_as_existing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://example.test/elsewhere"})

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "https://example.test/pr/1"), client(handler)
    )

    assert result.verified is True


def test_a_network_error_counts_as_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "https://example.test/pr/1"), client(handler)
    )

    assert result.verified is False
    assert result.effective_status is OutcomeStatus.NEEDS_HUMAN


@pytest.mark.parametrize(
    "status",
    [OutcomeStatus.NO_ACTION_NEEDED, OutcomeStatus.NEEDS_HUMAN, OutcomeStatus.FAILED],
)
def test_only_resolved_is_checked(status: OutcomeStatus) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not fetch anything")

    result = verify.verify(report(status, "https://example.test/pr/1"), client(handler))

    assert result.verified is None
    assert result.effective_status is status


def test_resolved_without_artifacts_has_nothing_to_check() -> None:
    result = verify.verify(report(OutcomeStatus.RESOLVED), client(ok))

    assert result.verified is None


def test_github_urls_get_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")

    assert verify.auth_headers("https://github.com/acme/api/pull/7") == {
        "Authorization": "Bearer ghp_secret"
    }
    assert verify.auth_headers("https://api.github.com/repos/acme/api") == {
        "Authorization": "Bearer ghp_secret"
    }


def test_jira_base_url_host_gets_basic_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "bot@acme.test")
    monkeypatch.setenv("JIRA_API_TOKEN", "tok")

    expected = base64.b64encode(b"bot@acme.test:tok").decode()
    assert verify.auth_headers("https://acme.atlassian.net/browse/VUL-1") == {
        "Authorization": f"Basic {expected}"
    }
    assert verify.auth_headers("https://other.atlassian.net/browse/X-1") == {}


def test_unknown_hosts_are_fetched_anonymously(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")

    assert verify.auth_headers("https://confluence.acme.test/page/1") == {}


def test_a_lookalike_host_does_not_get_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")

    assert verify.auth_headers("https://github.com.evil.test/acme/api") == {}


# --- web URLs are checked through the API they describe -----------------------


@pytest.mark.parametrize(
    ("web", "api"),
    [
        (
            "https://github.com/acme/api/pull/7",
            "https://api.github.com/repos/acme/api/issues/7",
        ),
        (
            "https://github.com/acme/api/issues/629",
            "https://api.github.com/repos/acme/api/issues/629",
        ),
        (
            "https://github.com/acme/api/issues/629#issuecomment-5575080102",
            "https://api.github.com/repos/acme/api/issues/comments/5575080102",
        ),
        (
            "https://github.com/acme/api/pull/7#issuecomment-1",
            "https://api.github.com/repos/acme/api/issues/comments/1",
        ),
        (
            "https://github.com/acme/api/pull/7#discussion_r99",
            "https://api.github.com/repos/acme/api/pulls/comments/99",
        ),
        (
            "https://github.com/acme/api/commit/0123abcd",
            "https://api.github.com/repos/acme/api/commits/0123abcd",
        ),
        (
            "https://github.com/acme/api/releases/tag/v1.2.3",
            "https://api.github.com/repos/acme/api/releases/tags/v1.2.3",
        ),
        ("https://github.com/acme/api", "https://api.github.com/repos/acme/api"),
    ],
)
def test_github_web_urls_map_to_the_api(web: str, api: str) -> None:
    assert verify.api_url(web) == api


def test_unrecognized_github_paths_pass_through() -> None:
    url = "https://github.com/acme/api/blob/main/README.md"
    assert verify.api_url(url) == url


def test_github_enterprise_uses_the_configured_api_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3")
    assert (
        verify.api_url("https://github.com/acme/api/pull/7")
        == "https://ghe.example/api/v3/repos/acme/api/issues/7"
    )


@pytest.mark.parametrize(
    ("web", "api"),
    [
        (
            "https://ghe.example/acme/api/pull/7",
            "https://ghe.example/api/v3/repos/acme/api/issues/7",
        ),
        (
            "https://ghe.example/acme/api/issues/629#issuecomment-55",
            "https://ghe.example/api/v3/repos/acme/api/issues/comments/55",
        ),
        (
            "https://ghe.example/acme/api/pull/7#discussion_r99",
            "https://ghe.example/api/v3/repos/acme/api/pulls/comments/99",
        ),
    ],
)
def test_github_enterprise_web_urls_map_to_the_api(
    monkeypatch: pytest.MonkeyPatch, web: str, api: str
) -> None:
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3")
    assert verify.api_url(web) == api


def test_github_enterprise_cloud_web_host_maps_to_its_api_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GHE.com puts the API on `api.<sub>.ghe.com`, the web on `<sub>.ghe.com`."""
    monkeypatch.setenv("GITHUB_API_URL", "https://api.acme.ghe.com")
    assert (
        verify.api_url("https://acme.ghe.com/acme/api/pull/7")
        == "https://api.acme.ghe.com/repos/acme/api/issues/7"
    )


def test_github_enterprise_api_urls_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3")
    for url in (
        "https://ghe.example/api/v3/repos/acme/api/issues/7",
        "https://ghe.example/api/v3/repos/acme/api",
        "https://ghe.example/api/v3/",
    ):
        assert verify.api_url(url) == url


def test_a_ghes_host_named_api_keeps_its_web_pages_on_that_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_API_URL", "https://api.ghe.example/api/v3")
    assert verify.api_url("https://api.ghe.example/acme/api/pull/7") == (
        "https://api.ghe.example/api/v3/repos/acme/api/issues/7"
    )
    assert verify.api_url("https://ghe.example/acme/api/pull/7") == (
        "https://ghe.example/acme/api/pull/7"
    )


def test_an_unconfigured_enterprise_host_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3")
    url = "https://ghe.evil.test/acme/api/pull/7"
    assert verify.api_url(url) == url
    monkeypatch.delenv("GITHUB_API_URL")
    assert verify.api_url("https://ghe.example/acme/api/pull/7") == (
        "https://ghe.example/acme/api/pull/7"
    )


def test_verification_fetches_the_enterprise_api_resource_with_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Enterprise web page is a 404 to a token; the API resource is not."""
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3")
    monkeypatch.setenv("GH_TOKEN", "ghp_x")
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("Authorization", "")))
        return httpx.Response(200 if request.url.path.startswith("/api/v3/") else 404)

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "https://ghe.example/o/r/pull/1"), client(handler)
    )

    assert result.verified is True
    assert seen == [("https://ghe.example/api/v3/repos/o/r/issues/1", "Bearer ghp_x")]


def test_jira_browse_maps_to_the_issue_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")
    assert (
        verify.api_url("https://acme.atlassian.net/browse/VUL-1")
        == "https://acme.atlassian.net/rest/api/3/issue/VUL-1"
    )
    other = "https://other.atlassian.net/browse/VUL-1"
    assert verify.api_url(other) == other, "only the configured site is ours to translate"


def test_verification_fetches_the_api_resource_with_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A private repository's pull request page is a 404 to any token; the
    API resource is what the credentials reach."""
    monkeypatch.setenv("GH_TOKEN", "ghp_x")
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("Authorization", "")))
        return httpx.Response(200 if request.url.host == "api.github.com" else 404)

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "https://github.com/acme/api/pull/7"), client(handler)
    )

    assert result.verified is True
    assert seen == [("https://api.github.com/repos/acme/api/issues/7", "Bearer ghp_x")]


def test_gh_token_is_accepted_for_github_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghp_cli")
    assert verify.auth_headers("https://api.github.com/repos/a/b") == {
        "Authorization": "Bearer ghp_cli"
    }


def test_verification_re_mints_a_github_token_on_401(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    script = tmp_path / "mint.py"
    script.write_text("print('ghs_fresh')")
    monkeypatch.setenv("GITHUB_TOKEN_COMMAND", f"{__import__('sys').executable} {script}")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_stale")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization", ""))
        return httpx.Response(200 if seen[-1] == "Bearer ghs_fresh" else 401)

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "https://github.com/acme/api/pull/7"), client(handler)
    )

    assert result.verified is True
    assert seen == ["Bearer ghs_stale", "Bearer ghs_fresh"]


def test_connector_verify_source_error_fails_closed_without_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A connector SourceError during verification records failure without falling back to HTTP."""
    http_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(str(request.url))
        return httpx.Response(200)

    def faulting_check(url: str) -> bool | None:
        raise SourceError("fake: connector exited 1 during verify_artifact")

    with caplog.at_level(logging.WARNING):
        result = verify.verify(
            report(OutcomeStatus.RESOLVED, "https://example.test/pr/1"),
            client(handler),
            check=faulting_check,
        )

    assert result.verified is False
    assert result.outcome is OutcomeStatus.RESOLVED
    assert result.effective_status is OutcomeStatus.NEEDS_HUMAN
    assert http_calls == []
    assert any("artifact unreachable" in record.message for record in caplog.records)


# --- credentials go only to trusted HTTPS origins -----------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com/repos/o/r/issues/1",
        "http://github.com/acme/api",
        "https://api.github.com:8443/repos/o/r/issues/1",
        "https://github.com:80/acme/api",
        "https://api.github.com:0/repos/o/r/issues/1",
        "https://gist.github.com/acme/1",
        "https://evil.api.github.com/repos/o/r",
        "ftp://api.github.com/repos/o/r",
    ],
)
def test_github_token_is_withheld_off_the_trusted_https_origins(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")

    assert verify.auth_headers(url) == {}


@pytest.mark.parametrize(
    "url",
    [
        "https://api.github.com/repos/o/r",
        "https://api.github.com:443/repos/o/r",
        "HTTPS://API.GITHUB.COM/repos/o/r",
        "https://github.com/acme/api",
    ],
)
def test_github_token_reaches_the_trusted_https_origins(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")

    assert verify.auth_headers(url) == {"Authorization": "Bearer ghp_secret"}


def test_github_enterprise_token_is_bound_to_the_configured_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example:8443/api/v3")

    assert verify.auth_headers("https://ghe.example:8443/api/v3/repos/o/r") == {
        "Authorization": "Bearer ghp_secret"
    }
    assert verify.auth_headers("https://ghe.example/api/v3/repos/o/r") == {}
    assert verify.auth_headers("http://ghe.example:8443/api/v3/repos/o/r") == {}


def test_an_insecure_github_enterprise_api_url_gets_no_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("GITHUB_API_URL", "http://ghe.example/api/v3")

    assert verify.auth_headers("http://ghe.example/api/v3/repos/o/r") == {}


@pytest.mark.parametrize(
    "url",
    [
        "http://acme.atlassian.net/rest/api/3/issue/VUL-1",
        "https://acme.atlassian.net:8443/rest/api/3/issue/VUL-1",
        "https://sub.acme.atlassian.net/rest/api/3/issue/VUL-1",
    ],
)
def test_jira_credentials_are_withheld_off_the_configured_https_origin(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "bot@acme.test")
    monkeypatch.setenv("JIRA_API_TOKEN", "tok")

    assert verify.auth_headers(url) == {}


def test_an_insecure_jira_base_url_gets_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_BASE_URL", "http://jira.acme.test")
    monkeypatch.setenv("JIRA_EMAIL", "bot@acme.test")
    monkeypatch.setenv("JIRA_API_TOKEN", "tok")

    assert verify.auth_headers("http://jira.acme.test/rest/api/3/issue/VUL-1") == {}


def test_a_direct_http_api_artifact_is_fetched_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "fake-audit-token")
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "bot@acme.test")
    monkeypatch.setenv("JIRA_API_TOKEN", "tok")
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("Authorization")))
        return httpx.Response(200)

    result = verify.verify(
        report(
            OutcomeStatus.RESOLVED,
            "http://api.github.com/repos/o/r/issues/1",
            "http://acme.atlassian.net/rest/api/3/issue/VUL-1",
        ),
        client(handler),
    )

    assert result.verified is True
    assert seen == [
        ("http://api.github.com/repos/o/r/issues/1", None),
        ("http://acme.atlassian.net/rest/api/3/issue/VUL-1", None),
    ]


def test_an_http_tracker_web_url_is_checked_over_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    monkeypatch.setenv("JIRA_BASE_URL", "https://acme.atlassian.net")
    monkeypatch.setenv("JIRA_EMAIL", "bot@acme.test")
    monkeypatch.setenv("JIRA_API_TOKEN", "tok")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        seen.append(str(request.url))
        return httpx.Response(200)

    result = verify.verify(
        report(
            OutcomeStatus.RESOLVED,
            "http://github.com/acme/api/pull/7",
            "http://acme.atlassian.net/browse/VUL-1",
        ),
        client(handler),
    )

    assert result.verified is True
    assert seen == [
        "https://api.github.com/repos/acme/api/issues/7",
        "https://acme.atlassian.net/rest/api/3/issue/VUL-1",
    ]


def test_a_401_off_the_trusted_origin_does_not_mint_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    marker = tmp_path / "minted"
    script = tmp_path / "mint.py"
    script.write_text(f"open({str(marker)!r}, 'w').close(); print('ghs_fresh')")
    monkeypatch.setenv("GITHUB_TOKEN_COMMAND", f"{__import__('sys').executable} {script}")

    result = verify.verify(
        report(OutcomeStatus.RESOLVED, "http://api.github.com/repos/o/r"),
        client(lambda request: httpx.Response(401)),
    )

    assert result.verified is False
    assert not marker.exists()


def test_a_failed_token_refresh_is_a_failed_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """A helper that cannot mint a token fails verification; it does not escape
    and cost the run its record (ADR-007)."""
    script = tmp_path / "mint.py"
    script.write_text("import sys\nsys.stderr.write('x' * 5000)\nsys.exit(3)\n")
    monkeypatch.setenv("GITHUB_TOKEN_COMMAND", f"{__import__('sys').executable} {script}")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_stale")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization", ""))
        return httpx.Response(401)

    with caplog.at_level("WARNING", logger="tina.verify"):
        result = verify.verify(
            report(OutcomeStatus.RESOLVED, "https://github.com/acme/api/pull/7"), client(handler)
        )

    assert result.verified is False
    assert result.outcome is OutcomeStatus.RESOLVED
    assert result.effective_status is OutcomeStatus.NEEDS_HUMAN
    assert seen == ["Bearer ghs_stale"], "no retry without a fresh token"
    (warning,) = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warning.getMessage() == "artifact credentials unavailable"
    error = warning.__dict__["error"]
    assert "GITHUB_TOKEN_COMMAND" in error
    assert len(error) < 1000, "the helper's stderr is truncated"
