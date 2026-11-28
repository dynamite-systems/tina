"""Human-facing output. The other half of the boundary from `tina.log`.

`tina.log` owns stdout: one JSON object per line, for whatever is collecting run
records. This module owns stderr: prose for the person who ran the command. The
two never overlap, and styling here is decorative only — every line reads the
same with ANSI stripped.
"""

from __future__ import annotations

import typer

ERROR = typer.colors.RED
OK = typer.colors.GREEN
DIM = typer.colors.BRIGHT_BLACK
DRY_RUN = typer.colors.YELLOW


def error(message: str, cause: str = "", fix: str = "") -> None:
    """Render a failure on stderr as `✗ message` plus what is known about it.

    `Cause:`/`Fix:` are omitted entirely when empty, so an error with no useful
    remedy is a single line rather than a label with nothing after it.
    """
    typer.echo(typer.style("✗ ", fg=ERROR) + message, err=True)
    if cause:
        typer.echo(typer.style("  Cause: ", fg=DIM) + cause, err=True)
    if fix:
        typer.echo(typer.style("  Fix:   ", fg=DIM) + fix, err=True)


def dry_run_header(skipped: str = "no workers will be enqueued") -> None:
    """Open a preview. Nothing printed after this line changed anything.

    `skipped` names what this particular preview is not doing; the default is
    dispatch's, so its header is unchanged to the byte.
    """
    typer.echo(typer.style("Dry run", fg=DRY_RUN) + f" — {skipped}\n", err=True)


def would(message: str) -> None:
    """One thing a real run would have done, indented under the header."""
    typer.echo("  " + message, err=True)


def dry_run_footer(summary: str = "", action: str = "enqueue") -> None:
    """Close a preview, with an optional tally.

    `summary` is omitted when empty, the same way `error()` drops an empty
    `Cause:`/`Fix:` rather than printing a label with nothing after it.
    `action` completes "Run without --dry-run to …"; the default is dispatch's.
    """
    typer.echo("", err=True)
    if summary:
        typer.echo(summary, err=True)
        typer.echo("", err=True)
    typer.echo(typer.style(f"Run without --dry-run to {action}.", fg=DIM), err=True)


def counts(heading: str, tallies: dict[str, int | str]) -> None:
    """A heading and its tallies, for `tina status`.

    The labels are printed as given and are not padded: `status` passes two that
    are already the same width, and padding a two-row block would be machinery
    for a column that is already aligned.
    """
    typer.echo(typer.style(heading, bold=True) + "\n", err=True)
    for label, value in tallies.items():
        typer.echo(f"  {label}: {value}", err=True)


def check(name: str, ok: bool, detail: str = "") -> None:
    """One `tina doctor` verdict: a mark, the probe, and what it found."""
    mark = typer.style("✓", fg=OK) if ok else typer.style("✗", fg=ERROR)
    line = f"{mark} {name}"
    if detail:
        line += typer.style(f" — {detail}", fg=DIM)
    typer.echo(line, err=True)
