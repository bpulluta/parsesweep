"""`extract` command and helpers."""

from __future__ import annotations

import json
import sys
import time

import click
from dotenv import load_dotenv
from rich.markup import escape

from psweep.cli import run_log
from psweep.cli.commands import domain_option
from psweep.config import RuntimeConfigError
from psweep.exceptions import ParseSweepError
from psweep.extraction.document_utils import SUPPORTED_EXTENSIONS
from psweep.extraction.llm_factory import DEFAULT_MAX_CONTEXT
from psweep.pipeline import _execute_extraction, _prepare_extraction


def _duration(seconds: float) -> str:
    """Compact wall-clock duration such as ``42s`` or ``8m 05s``."""
    minutes, secs = divmod(round(seconds), 60)
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def _render_extraction(plan, view):
    """Give each running document a live row and a lasting line when it finishes."""
    progress = view.make_progress()
    if progress is None:

        def record_progress(doc_path, result):
            if result is None:
                return
            if result["success"]:
                run_log.record(f"ok {doc_path.name}: {result['items']} items")
            else:
                run_log.record(f"FAILED {doc_path.name}: {result['error']}")

        return _execute_extraction(plan, on_progress=record_progress)
    if not plan["pending"]:
        return _execute_extraction(plan)
    if plan["reused"]:
        view.info(
            f"Reusing {len(plan['reused'])} verified record(s); "
            f"extracting {len(plan['pending'])} document(s)"
        )
    # "Preparing" covers optional page/section targeting before any document starts.
    overall = progress.add_task("Preparing", total=len(plan["pending"]))
    running = {}

    def on_progress(doc_path, result):
        if result is None:
            progress.update(overall, description="Extracting")
            running[doc_path] = (
                progress.documents.add_task(escape(doc_path.name)),
                time.monotonic(),
            )
            return
        row, started = running.pop(doc_path)
        progress.documents.remove_task(row)
        took = _duration(time.monotonic() - started)
        if result["success"]:
            view.status("success", f"{doc_path.name}: {result['items']} items", took)
        else:
            view.status("error", f"{doc_path.name}: {result['error']}", took)
        progress.advance(overall)

    with progress:
        return _execute_extraction(plan, on_progress=on_progress)


@click.command(epilog=f"Supported file types: {', '.join(sorted(SUPPORTED_EXTENSIONS))}")
@click.argument("path", type=click.Path(), required=False)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True),
    default=None,
    help="Domain run config file (RECOMMENDED — schema, model, and paths derive from it)",
)
@click.option(
    "--show-effective-config",
    is_flag=True,
    help="Print resolved command inputs with source attribution and continue",
)
@click.option(
    "--validate-config",
    "validate_config_only",
    is_flag=True,
    help="Validate resolved command inputs and exit without extracting",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output directory (default: outputs/<domain>/extracted)",
)
@click.option(
    "--schema",
    "-s",
    type=click.Path(exists=True),
    required=False,
    help="Schema file (for quick testing without a config YAML)",
)
@click.option(
    "--model",
    default=None,
    help="LLM model name, or an alias defined in the run.yaml models: block. "
    "For Azure, use your deployment name (e.g. gpt-4o).",
)
@click.option(
    "--provider",
    type=click.Choice(
        ["openai", "azure", "anthropic", "gemini", "auto"],
        case_sensitive=False,
    ),
    default="auto",
    show_default=True,
    help="LLM provider (auto-detects from .env)",
)
@click.option(
    "--limit",
    "-n",
    type=click.IntRange(min=1),
    help="Process only first N pending files",
)
@click.option(
    "--target-limit",
    type=click.IntRange(min=1),
    default=None,
    help="Use only the first N targets (pilot runs).",
)
@click.option(
    "--fresh",
    is_flag=True,
    default=False,
    show_default=True,
    help="Reset the entire resolved extraction output "
    "after successful preflight and re-extract the selected documents. "
    "Valid raw OCR (.text) and targeting (.pages/.sections) "
    "caches are reused.",
)
@domain_option
@click.option(
    "--max-context",
    type=click.IntRange(min=1),
    default=DEFAULT_MAX_CONTEXT,
    show_default=True,
    help="Max document characters to process",
)
@click.option("--quiet", "-q", is_flag=True, help="Minimal output (machine-readable)")
@click.option("--verbose", "-v", is_flag=True, help="Detailed output with statistics")
@click.option("--debug", is_flag=True, help="Debug mode with full logs")
@click.option(
    "--pages",
    type=str,
    default=None,
    help='Pages to extract (e.g., "27,68-73"). Only for single PDF files.',
)
@click.option(
    "--pages-csv",
    type=click.Path(exists=True),
    default=None,
    help="CSV file mapping documents to page ranges",
)
def extract(
    path: str | None,  # noqa: ARG001 - read via _explicit_cli_overrides
    config_path: str | None,
    show_effective_config: bool,
    validate_config_only: bool,
    output: str | None,  # noqa: ARG001 - read via _explicit_cli_overrides
    schema: str | None,
    model: str,  # noqa: ARG001 - read via _explicit_cli_overrides
    provider: str,
    limit: int | None,  # noqa: ARG001 - read via _explicit_cli_overrides
    target_limit: int | None,  # noqa: ARG001 - read via _explicit_cli_overrides
    fresh: bool,
    domain: str | None,  # noqa: ARG001 - read via _explicit_cli_overrides
    max_context: int,
    quiet: bool,
    verbose: bool,
    debug: bool,
    pages: str | None,  # noqa: ARG001 - read via _explicit_cli_overrides
    pages_csv: str | None,  # noqa: ARG001 - read via _explicit_cli_overrides
):
    """Extract structured data from documents using an LLM.

    Reads every supported file type (listed below; recordings are
    transcribed) from PATH (default: the domain's curated discovery
    directory) and writes one JSON file per document to the output directory.
    Already-processed files are skipped by default; pass --fresh to re-extract
    documents that already have output JSON (cached text/sidecars are still
    reused). Output defaults to ``outputs/<domain>/extracted/`` when --output is omitted;
    run ``psweep extract --help`` for every option and its default.

    Examples
    --------
    ::

        psweep extract --config config/my_domain/run.yaml --fresh
        psweep extract --config config/my_domain/run.yaml --target-limit 3
        psweep extract docs/ --schema config/my_domain/schema.json
        psweep extract docs/ --schema s.json --model gpt-4o --provider azure
    """
    from psweep.cli.commands import (
        _explicit_cli_overrides,
        _print_effective_config,
        _resolve_runtime_command_inputs,
        begin_run,
    )
    from psweep.cli.run_log import attach_run_log

    view = begin_run("extract", quiet=quiet, verbose=verbose, debug=debug)

    load_dotenv()
    cli_overrides = _explicit_cli_overrides(
        [
            "path",
            "schema",
            "output",
            "pages_csv",
            "pages",
            "provider",
            "model",
            "limit",
            "target_limit",
            "max_context",
            "fresh",
            "domain",
        ]
    )

    try:
        resolved_inputs = _resolve_runtime_command_inputs(
            command_name="extract",
            config_path=config_path,
            cli_values=cli_overrides,
        )
    except RuntimeConfigError as exc:
        view.error("Runtime config resolution failed", str(exc))
        sys.exit(1)

    if not validate_config_only:
        attach_run_log(
            "extract",
            domain=resolved_inputs.get("domain"),
            config_path=config_path,
        )

    if show_effective_config and not view.is_quiet:
        _print_effective_config("extract", resolved_inputs)
    resolved_inputs.setdefault("max_context", max_context)
    resolved_inputs.setdefault("provider", provider)
    try:
        plan = _prepare_extraction(
            resolved_inputs,
            fresh=fresh,
            config_path=config_path,
            validate_only=validate_config_only,
        )
        if validate_config_only:
            if view.is_quiet:
                click.echo(
                    json.dumps(
                        {
                            "command": "extract",
                            "status": "valid",
                            "resolved": {
                                k: v for k, v in resolved_inputs.items() if not k.startswith("_")
                            },
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
            else:
                view.success("Runtime config validation passed for extract command")
            return
        view.header("DOCUMENT EXTRACTION")
        header = {
            "Input": str(resolved_inputs["path"]),
            "Files": str(len(plan["documents"])),
            "Model": plan["llm"]["model"],
            "Output": str(plan["output"]),
        }
        if resolved_inputs.get("target_limit") is not None:
            header["Target Limit"] = str(resolved_inputs["target_limit"])
        view.config(header)

        outcome = _render_extraction(plan, view)
    except (ParseSweepError, OSError, ValueError, TypeError) as exc:
        view.error("Extraction failed", str(exc))
        raise click.exceptions.Exit(1) from exc
    run_log.record_result(
        "extract",
        status=outcome.status,
        successful=outcome.successful,
        failed=outcome.failed,
        manifest=outcome.manifest_path,
    )
    if view.is_quiet:
        click.echo(str(outcome.manifest_path))
    else:
        if outcome.status == "reused":
            view.success(f"All {outcome.successful} file(s) already processed (verified reuse)")
        withdrawn = [str(path.relative_to(outcome.output_dir)) for path in outcome.withdrawn]
        view.summary(
            {
                "Status": outcome.status,
                "Successful": str(outcome.successful),
                "Failed": str(outcome.failed),
                "Items": str(outcome.total_items),
                "Known Cost": f"${outcome.total_cost:.4f}",
                "Unknown Cost Calls": str(outcome.unknown_cost_calls),
                **({"Withdrawn": str(len(withdrawn))} if withdrawn else {}),
            },
            title="Extraction Summary",
        )
        view.notes(withdrawn, title="Withdrawn (source document no longer in input)")
        view.outputs(
            {
                "Extracted data": str(outcome.output_dir),
                "Run manifest": str(outcome.manifest_path),
            }
        )
        if outcome.exit_code == 0:
            compile_cmd = (
                f"pixi run psweep compile --config {config_path}"
                if config_path
                else (f"pixi run psweep compile {outcome.output_dir} --schema {schema}")
            )
            view.next_steps([f"Compile into a spreadsheet: {compile_cmd}"])
    raise click.exceptions.Exit(outcome.exit_code)
