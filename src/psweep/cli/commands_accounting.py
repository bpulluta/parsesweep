"""Read or refresh the retained run accounting report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click

from psweep.compilation.accounting import build_pipeline_accounting
from psweep.utils.file_io import atomic_json
from psweep.workspace import Workspace


def write_accounting_report(output_dir: Path, payload: dict[str, Any]) -> Path:
    """Publish only the accounting snapshot, keeping the old file on failure."""
    path = output_dir / "run_accounting.json"
    atomic_json(path, payload)
    return path


def _validate_workspace(workspace: Workspace) -> None:
    """Do not read or refresh a different workspace through a redirected root."""
    cwd = Path.cwd().resolve()
    for path in (
        workspace.root,
        workspace.discovered,
        workspace.extracted,
        workspace.compiled,
        workspace.reconciliation_cache,
    ):
        if path.resolve() != cwd / path:
            raise click.ClickException(f"Redirected workspace path: {path}")
    if not workspace.root.is_dir():
        raise click.ClickException(f"Domain directory not found: {workspace.root}")


@click.command()
@click.argument("domain")
@click.option("--write", is_flag=True, help="Also atomically refresh compiled/run_accounting.json.")
def accounting(domain: str, write: bool) -> None:
    """Print retained run accounting as JSON without running pipeline stages."""
    try:
        workspace = Workspace(domain)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="DOMAIN") from exc

    try:
        _validate_workspace(workspace)
        payload = build_pipeline_accounting(
            domain=domain, extraction_dir=workspace.extracted, output_dir=workspace.compiled
        )
        if write:
            write_accounting_report(workspace.compiled, payload)
        click.echo(json.dumps(payload, indent=2, allow_nan=False))
    except (OSError, ValueError, RuntimeError) as exc:
        raise click.ClickException(f"Could not report accounting: {exc}") from exc
