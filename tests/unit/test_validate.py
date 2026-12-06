from __future__ import annotations

from pathlib import Path

import pytest

from tina import validate

CONFIG = """
harness = "pi"

[harnesses.pi]
command = ["pi", "--prompt-file", "{prompt_file}"]

[remediate]
source = "jira"
query = "project = VUL"

[audit]
mode = "sweep"
"""

ROUTER = """\
---
name: remediate
description: Fix the vulnerability named by the work item.
---

# Router

Work item: $WORK_ITEM_KEY

- Code we own: follow [paths/code.md](paths/code.md).
- Anything else: stop.
"""

SWEEP = """\
---
name: audit
description: Sweep the repo for cruft and file issues.
---

Look around. Nothing here refers to a work item.
"""


def project(tmp_path: Path, router: str = ROUTER, paths: dict[str, str] | None = None) -> Path:
    (tmp_path / "tina.toml").write_text(CONFIG)
    remediate = tmp_path / "tracks" / "remediate"
    (remediate / "paths").mkdir(parents=True)
    (remediate / "SKILL.md").write_text(router)
    for name, text in (paths if paths is not None else {"code.md": "1. Fix it.\n"}).items():
        (remediate / "paths" / name).write_text(text)
    audit = tmp_path / "tracks" / "audit"
    audit.mkdir()
    (audit / "SKILL.md").write_text(SWEEP)
    return tmp_path / "tina.toml"


def test_a_conforming_project_passes_with_a_summary(tmp_path: Path) -> None:
    report = validate.validate(project(tmp_path))

    assert report.ok, report.errors
    assert report.summary[0] == "audit: (sweep)"
    assert report.summary[1] == "remediate: project = VUL"
    assert report.summary[-1].endswith("2 track(s) conform")
    assert report.warnings == []


def test_a_config_error_is_the_whole_report(tmp_path: Path) -> None:
    path = tmp_path / "tina.toml"
    path.write_text('harness = "pi"\n')

    report = validate.validate(path)

    assert len(report.errors) == 1
    assert "harness 'pi' has no [harnesses.pi]" in report.errors[0]
    assert report.summary == []


def test_a_missing_skill_directory_is_an_error(tmp_path: Path) -> None:
    path = project(tmp_path)
    (tmp_path / "tracks" / "audit" / "SKILL.md").unlink()

    report = validate.validate(path)

    assert any("[audit]: skill not found" in e for e in report.errors)


def test_frontmatter_must_name_the_directory(tmp_path: Path) -> None:
    report = validate.validate(project(tmp_path, ROUTER.replace("name: remediate", "name: fix")))

    assert any("does not match the skill directory" in e for e in report.errors)


def test_frontmatter_is_required(tmp_path: Path) -> None:
    report = validate.validate(project(tmp_path, "# No frontmatter\n"))

    assert any("missing or unterminated YAML frontmatter" in e for e in report.errors)


def test_a_quoted_name_is_decoded_before_it_is_checked(tmp_path: Path) -> None:
    router = ROUTER.replace("name: remediate", 'name: "remediate"  # the track')

    report = validate.validate(project(tmp_path, router))

    assert report.ok, report.errors


def test_crlf_frontmatter_passes(tmp_path: Path) -> None:
    path = project(tmp_path)
    (tmp_path / "tracks" / "remediate" / "SKILL.md").write_bytes(
        ROUTER.replace("\n", "\r\n").encode()
    )

    report = validate.validate(path)

    assert report.ok, report.errors


def test_a_folded_description_is_measured_by_its_decoded_value(tmp_path: Path) -> None:
    folded = "description: >-\n" + "  word\n" * 300
    report = validate.validate(
        project(
            tmp_path,
            ROUTER.replace("description: Fix the vulnerability named by the work item.", folded),
        )
    )

    assert any("description exceeds 1024 chars" in e for e in report.errors)


def test_a_literal_description_within_bounds_passes(tmp_path: Path) -> None:
    literal = "description: |\n  Fix the vulnerability\n  named by the work item.\n"
    report = validate.validate(
        project(
            tmp_path,
            ROUTER.replace("description: Fix the vulnerability named by the work item.\n", literal),
        )
    )

    assert report.ok, report.errors


def test_malformed_yaml_frontmatter_is_an_error(tmp_path: Path) -> None:
    router = ROUTER.replace("name: remediate", "name: [remediate")

    report = validate.validate(project(tmp_path, router))

    assert any("frontmatter is not valid YAML" in e for e in report.errors)


def test_frontmatter_must_be_a_mapping(tmp_path: Path) -> None:
    router = "---\n- remediate\n---\n\nWork item: $WORK_ITEM_KEY\n[paths/code.md](paths/code.md)\n"

    report = validate.validate(project(tmp_path, router))

    assert any("frontmatter must be a YAML mapping" in e for e in report.errors)


def test_nonstring_metadata_is_an_error(tmp_path: Path) -> None:
    router = ROUTER.replace(
        "description: Fix the vulnerability named by the work item.", "description: 42"
    )

    report = validate.validate(project(tmp_path, router))

    assert any("frontmatter 'description' must be a string" in e for e in report.errors)


def test_an_impossible_date_is_a_frontmatter_error(tmp_path: Path) -> None:
    report = validate.validate(
        project(
            tmp_path,
            ROUTER.replace(
                "description: Fix the vulnerability named by the work item.",
                "description: 2025-02-30",
            ),
        )
    )

    assert any("frontmatter is not valid YAML" in e for e in report.errors), report.errors


def test_a_literal_description_keeps_its_final_line_break(tmp_path: Path) -> None:
    literal = "description: |\n  " + "x" * 1024 + "\n"
    report = validate.validate(
        project(
            tmp_path,
            ROUTER.replace("description: Fix the vulnerability named by the work item.\n", literal),
        )
    )

    assert any("description exceeds 1024 chars" in e for e in report.errors), report.errors


def test_custom_yaml_tags_are_rejected(tmp_path: Path) -> None:
    router = ROUTER.replace("name: remediate", "name: !!python/object/apply:os.system ['true']")

    report = validate.validate(project(tmp_path, router))

    assert any("frontmatter is not valid YAML" in e for e in report.errors)


def test_non_utf8_skill_is_a_diagnostic_not_a_traceback(tmp_path: Path) -> None:
    path = project(tmp_path)
    (tmp_path / "tracks" / "remediate" / "SKILL.md").write_bytes(b"---\nname: \xff\n---\n")

    report = validate.validate(path)

    assert any("could not read skill" in e for e in report.errors)


def test_the_router_must_dispatch_to_files_that_exist(tmp_path: Path) -> None:
    report = validate.validate(project(tmp_path, paths={}))

    errors = "\n".join(report.errors)
    assert "dispatches to 'paths/code.md' which does not exist" in errors
    assert "reference 'paths/code.md' does not resolve" in errors


def test_an_orphan_path_is_dead_content(tmp_path: Path) -> None:
    report = validate.validate(
        project(tmp_path, paths={"code.md": "1.\n", "infra.md": "never dispatched\n"})
    )

    assert any("paths/infra.md: not referenced by the router" in e for e in report.errors)


def test_absolute_and_variable_indirected_references_are_rejected(tmp_path: Path) -> None:
    router = ROUTER + "\nSee /app/tracks/remediate/references/x.md and $SKILL_DIR/paths/y.md.\n"
    report = validate.validate(project(tmp_path, router))

    errors = "\n".join(report.errors)
    assert "absolute path reference '/app/tracks/remediate/references/x.md'" in errors
    assert "variable-indirected reference '$SKILL_DIR/paths/y.md'" in errors


def test_url_paths_are_not_absolute_references(tmp_path: Path) -> None:
    router = ROUTER + (
        "\nSee https://example.com/app/settings and"
        " [the docs](https://docs.example.com/home/user/guide).\n"
        "Or <http://example.com/etc/x>.\n"
    )
    report = validate.validate(project(tmp_path, router))

    assert report.ok, report.errors


def test_absolute_references_beside_urls_are_still_rejected(tmp_path: Path) -> None:
    router = ROUTER + (
        "\nSee https://example.com/app/settings, then /app/skills/task.md"
        " and [this](/home/user/skill.md), not file:///opt/x.md\n"
    )
    report = validate.validate(project(tmp_path, router))

    errors = "\n".join(report.errors)
    assert len(report.errors) == 3, errors
    assert "absolute path reference '/app/skills/task.md'" in errors
    assert "absolute path reference '/home/user/skill.md'" in errors
    assert "absolute path reference '/opt/x.md'" in errors


@pytest.mark.parametrize(
    "line",
    [
        "|https://example.com|/app/skills/task.md|",
        '{"url":"https://example.com","path":"/app/skills/task.md"}',
        "`https://example.com`/app/skills/task.md",
        "https:///app/skills/task.md",
    ],
)
def test_a_url_does_not_swallow_a_reference_glued_to_it(tmp_path: Path, line: str) -> None:
    report = validate.validate(project(tmp_path, ROUTER + "\n" + line + "\n"))

    assert any("'/app/skills/task.md'" in error for error in report.errors), report.errors


def test_unknown_tokens_in_prose_are_rejected_but_code_is_exempt(tmp_path: Path) -> None:
    router = ROUTER + "\nThen read $TICKET.\n\n```sh\necho $HOME\n```\n\nRun `echo $PATH`.\n"
    report = validate.validate(project(tmp_path, router))

    assert len(report.errors) == 1
    assert "'$TICKET' is not substituted by tina" in report.errors[0]


def test_the_work_item_token_is_an_error_on_a_sweep(tmp_path: Path) -> None:
    path = project(tmp_path)
    (tmp_path / "tracks" / "audit" / "SKILL.md").write_text(SWEEP + "\nItem: $WORK_ITEM_KEY\n")

    report = validate.validate(path)

    assert any("sweep track has no work item" in e for e in report.errors)


def test_shared_reference_drift_is_an_error(tmp_path: Path) -> None:
    path = project(tmp_path)
    canonical = tmp_path / "tracks" / "remediate" / "references"
    canonical.mkdir()
    (canonical / "shared.md").write_text("The truth.\n")
    copy = tmp_path / "tracks" / "audit" / "references"
    copy.mkdir()
    (copy / "shared.md").write_text(
        "<!-- shared: remediate/references/shared.md -->\n\nA stale copy.\n"
    )

    report = validate.validate(path)

    assert any("diverges from its canonical copy" in e for e in report.errors)

    (copy / "shared.md").write_text(
        "<!-- shared: remediate/references/shared.md -->\n\nThe truth.\n"
    )
    assert validate.validate(path).ok


def test_an_orphan_skill_directory_is_a_warning_not_an_error(tmp_path: Path) -> None:
    path = project(tmp_path)
    stray = tmp_path / "tracks" / "stray"
    stray.mkdir()
    (stray / "SKILL.md").write_text("---\nname: stray\ndescription: x\n---\n")

    report = validate.validate(path)

    assert report.ok
    assert len(report.warnings) == 1
    assert "stray has no track table" in report.warnings[0]


def test_only_scopes_the_skill_checks_and_skips_the_orphan_warning(tmp_path: Path) -> None:
    path = project(tmp_path, paths={})
    stray = tmp_path / "tracks" / "stray"
    stray.mkdir()
    (stray / "SKILL.md").write_text("---\nname: stray\ndescription: x\n---\n")

    report = validate.validate(path, only="audit")

    assert report.ok, "remediate's broken path is out of scope"
    assert report.summary[0] == "audit: (sweep)"
    assert report.warnings == []


def test_only_with_an_unknown_track_is_an_error(tmp_path: Path) -> None:
    report = validate.validate(project(tmp_path), only="nope")

    assert not report.ok
    assert "no track named 'nope'" in report.errors[0]


def test_a_disabled_track_is_still_checked(tmp_path: Path) -> None:
    path = project(tmp_path, paths={})
    path.write_text(
        CONFIG.replace('query = "project = VUL"', 'query = "project = VUL"\nenabled = false')
    )

    report = validate.validate(path)

    assert not report.ok
    assert any("paths/code.md" in e for e in report.errors)


def test_a_tracks_dir_override_is_where_the_skills_are_read_from(tmp_path: Path) -> None:
    """An embedder's skills may live far from its registry."""
    path = project(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (tmp_path / "tracks").rename(elsewhere)

    assert not validate.validate(path).ok, "the config's own tracks_dir no longer resolves"
    report = validate.validate(path, tracks_dir=elsewhere)
    assert report.ok, report.errors
    assert report.summary[-1].startswith(str(elsewhere))
