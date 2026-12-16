"""`compile` command."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, UTC
from pathlib import Path
from typing import Any

import click

from psweep.cli import run_log
from psweep.cli.commands import domain_option
from psweep.cli.commands_accounting import write_accounting_report
from psweep.cli.ui import (
    Verbosity,
    console,
    get_verbosity,
    print_error,
    print_info,
    print_success,
    print_warning,
    with_status,
)
from psweep.compilation.data_compiler import DataCompiler
from psweep.compilation.input_provenance import (
    DEFAULT_PROVENANCE_POLICY,
    analyze_compile_input_provenance,
    select_compile_inputs,
)
from psweep.config import RuntimeConfigError
from psweep.outcomes import exit_code
from psweep.utils.file_io import artifact_sha256
from psweep.workspace import Workspace
from psweep.compilation.accounting import (
    build_pipeline_accounting,
    llm_accounting,
    write_compilation_run_manifest,
)


def _refresh_compile_accounting(domain: str, input_dir: Path, output_dir: Path) -> Path | None:
    try:
        accounting = build_pipeline_accounting(
            domain=domain, extraction_dir=input_dir, output_dir=output_dir
        )
        return write_accounting_report(output_dir, accounting)
    except (OSError, ValueError, RuntimeError) as exc:
        logging.getLogger(__name__).warning("run_accounting.json could not be written: %s", exc)
        return None


def _reconciliation_usage_rows(costs: dict[str, Any]) -> dict[str, str]:
    if not costs:
        return {}
    llm = llm_accounting(costs)
    attempts = llm["attempts"]
    unpriced = llm["unpriced_attempts"]
    rows = {
        "Reconciliation LLM Attempts": "Unknown" if attempts is None else str(attempts),
        "Reconciliation Unpriced Attempts": "Unknown" if unpriced is None else str(unpriced),
    }
    if llm["cost_usd"] is not None:
        rows["Reconciliation LLM Cost (USD)"] = f"${llm['cost_usd']}"
    else:
        rows["Reconciliation LLM Cost (USD)"] = "Unknown"
        if llm["known_cost_usd"] is not None:
            rows["Reconciliation Known Cost (USD)"] = f"${llm['known_cost_usd']} (subtotal)"
    return rows


def _build_dedup_preview_report(
    *,
    schema_info: dict[str, Any],
    dedup_preview: dict[str, Any],
    rows_before_dedup: int,
) -> dict[str, Any]:
    """Build a stable dry-run report payload for machine-readable output."""
    return {
        "schema_type": schema_info["type"],
        "main_array_key": schema_info["main_array_key"],
        "rows_before_dedup": rows_before_dedup,
        "rows_after_dedup": rows_before_dedup - dedup_preview["duplicates_removed"],
        "duplicates_removed": dedup_preview["duplicates_removed"],
        "key_fields": dedup_preview["key_fields"],
        "compare_columns": dedup_preview["compare_columns"],
        "warnings": dedup_preview.get("warnings") or [],
        "suspicious_groups_count": dedup_preview.get("suspicious_groups_count", 0),
        "suspicious_groups_by_severity": dedup_preview.get("suspicious_groups_by_severity")
        or {
            "high": 0,
            "medium": 0,
            "low": 0,
        },
        "suspicious_groups": dedup_preview.get("suspicious_groups") or [],
        "duplicate_groups": dedup_preview["duplicate_groups"],
    }


def _should_fail_on_suspicious(
    preview_report: dict[str, Any],
    threshold: str,
) -> bool:
    """Return whether suspicious-group counts meet or exceed the requested threshold."""
    if threshold == "none":
        return False

    severity_counts = preview_report.get("suspicious_groups_by_severity") or {}
    if threshold == "high":
        return severity_counts.get("high", 0) > 0
    if threshold == "medium":
        return severity_counts.get("high", 0) > 0 or severity_counts.get("medium", 0) > 0
    if threshold == "low":
        return preview_report.get("suspicious_groups_count", 0) > 0

    return False


def _should_fail_on_provenance(
    *,
    provenance_policy: str,
    provenance_warnings: list[str],
) -> bool:
    """Return whether provenance warnings should hard-fail compilation."""
    from psweep.security import protected_mode

    return (protected_mode() or provenance_policy == "fail") and bool(provenance_warnings)


@click.command()
@click.argument("extracted_dir", type=click.Path(exists=True), required=False)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True),
    default=None,
    help="Domain run config file (RECOMMENDED — schema and paths derive from it)",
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
    help="Validate resolved command inputs and exit without compiling",
)
@click.option(
    "--schema",
    "-s",
    type=click.Path(exists=True),
    required=False,
    help="Schema file (for quick testing without a config YAML)",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output directory (default: outputs/<domain>/compiled)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Preview compilation and deduplication without writing output files",
)
@click.option(
    "--report-format",
    type=click.Choice(["text", "json"], case_sensitive=False),
    default="text",
    show_default=True,
    help="Dry-run preview output format",
)
@click.option(
    "--fail-on-suspicious",
    type=click.Choice(["none", "high", "medium", "low"], case_sensitive=False),
    default="none",
    show_default=True,
    help=(
        "With --dry-run, exit non-zero when suspicious "
        "duplicate groups meet this severity threshold"
    ),
)
@click.option(
    "--provenance-policy",
    type=click.Choice(["warn", "fail"], case_sensitive=False),
    default=DEFAULT_PROVENANCE_POLICY,
    show_default=True,
    help=(
        "How to handle compile input provenance warnings "
        "(missing schema_id, unresolved artifact_id, mixed lineage/orphan records)."
    ),
)
@click.option(
    "--fresh",
    is_flag=True,
    default=False,
    help=(
        "Clear the compiled output directory (stale CSV/XLSX) before writing new "
        "results. Pair with 'extract --fresh' for a guaranteed clean pipeline."
    ),
)
@domain_option
@click.option("--quiet", "-q", is_flag=True, help="Minimal output (machine-readable)")
@click.option("--verbose", "-v", is_flag=True, help="Detailed output with statistics")
@click.option("--debug", is_flag=True, help="Debug mode with full logs")
def compile(  # noqa: A001 - public CLI command name
    extracted_dir: str | None,
    config_path: str | None,
    show_effective_config: bool,
    validate_config_only: bool,
    schema: str | None,
    output: str | None,
    dry_run: bool,
    report_format: str,
    fail_on_suspicious: str,
    provenance_policy: str,
    fresh: bool,
    domain: str | None,  # noqa: ARG001 - read via _explicit_cli_overrides
    quiet: bool,
    verbose: bool,
    debug: bool,
) -> None:
    """Compile extracted JSON files into clean Excel/CSV output.

    Reads per-document JSON files from EXTRACTED_DIR (default:
    outputs/<domain>/extracted), deduplicates records using the schema's identity rules, and
    writes a consolidated Excel and/or CSV file to the output directory.

    Use --fresh to clear the compiled output directory (stale CSV/XLSX) before
    writing new results. Pair with 'extract --fresh' for a guaranteed clean pipeline run.

    Run ``psweep compile --help`` for every option and its default.

    Examples
    --------
    ::

        psweep compile --config config/my_domain/run.yaml
        psweep compile outputs/my_domain/extracted --schema config/my_domain/schema.json
        psweep compile outputs/my_domain/extracted --schema s.json --dry-run --verbose
    """
    from psweep.cli.commands import (
        _explicit_cli_overrides,
        _print_effective_config,
        _resolve_runtime_command_inputs,
        begin_run,
    )
    from psweep.cli.run_log import attach_run_log

    view = begin_run("compile", quiet=quiet, verbose=verbose, debug=debug)

    cli_overrides = _explicit_cli_overrides(
        [
            "extracted_dir",
            "schema",
            "output",
            "dry_run",
            "report_format",
            "fail_on_suspicious",
            "provenance_policy",
            "fresh",
            "domain",
        ]
    )

    try:
        resolved_inputs = _resolve_runtime_command_inputs(
            command_name="compile",
            config_path=config_path,
            cli_values=cli_overrides,
        )
        from psweep.config.runtime_config_loader import resolve_compilation_metadata

        resolved_inputs["_schema_metadata"] = resolve_compilation_metadata(resolved_inputs)
    except RuntimeConfigError as exc:
        view.error("Runtime config resolution failed", str(exc))
        sys.exit(1)

    dry_run = resolved_inputs.get("dry_run", dry_run)
    report_format = resolved_inputs.get("report_format", report_format)
    emit_json_report = dry_run and report_format.lower() == "json"

    if not validate_config_only:
        attach_run_log(
            "compile",
            domain=resolved_inputs.get("domain"),
            config_path=config_path,
            announce=not emit_json_report,
        )

    if show_effective_config and not get_verbosity().is_quiet:
        _print_effective_config("compile", resolved_inputs)
        console.print()

    if validate_config_only:
        if get_verbosity().is_quiet:
            click.echo(
                json.dumps(
                    {
                        "command": "compile",
                        "status": "valid",
                        "resolved": {
                            key: value
                            for key, value in resolved_inputs.items()
                            if not key.startswith("_")
                        },
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print_success("Runtime config validation passed for compile command")
        return

    extracted_dir = resolved_inputs["extracted_dir"]
    schema = resolved_inputs["schema"]
    output = resolved_inputs["output"]
    fail_on_suspicious = resolved_inputs.get("fail_on_suspicious", fail_on_suspicious)
    provenance_policy = (
        str(resolved_inputs.get("provenance_policy", provenance_policy)).strip().lower()
    )

    input_dir = Path(extracted_dir)
    if not input_dir.exists():
        print_error("Input directory not found", input_dir.as_posix())
        sys.exit(1)

    output_dir = Path(output)
    base_name = Workspace(resolved_inputs["domain"]).compiled_name

    try:
        selected = select_compile_inputs(input_dir)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if not selected.records:
        raise click.ClickException(selected.empty_message(input_dir))

    if fail_on_suspicious != "none" and not dry_run:
        print_error(
            "Invalid option combination",
            "--fail-on-suspicious only applies with --dry-run",
        )
        sys.exit(1)

    try:
        input_provenance_warnings = analyze_compile_input_provenance(selected)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    would_fail_on_provenance = _should_fail_on_provenance(
        provenance_policy=provenance_policy,
        provenance_warnings=input_provenance_warnings,
    )

    if not emit_json_report:
        view.header("COMPILATION")

    matched_schema = Path(schema)
    if not matched_schema.exists():
        print_error("Schema not found", matched_schema.as_posix())
        sys.exit(1)

    schema_metadata = resolved_inputs["_schema_metadata"]
    if not emit_json_report and not view.is_quiet:
        view.config(
            {
                "Input": str(input_dir),
                "Output": str(output_dir),
                "Schema": str(matched_schema),
            }
        )

    if not emit_json_report:
        view.phase("Analyzing schema structure")

    def print_compile_message(message: str) -> None:
        if not emit_json_report:
            console.print(message, markup=False)

    compiler = DataCompiler(
        schema_metadata=schema_metadata,
        inputs=resolved_inputs,
        verbose=view.verbosity.shows_detail,
        debug=view.verbosity is Verbosity.DEBUG,
        printer=print_compile_message,
    )
    compile_started_at = datetime.now(UTC)
    if would_fail_on_provenance and emit_json_report:
        click.echo(
            json.dumps(
                {
                    "warnings": input_provenance_warnings,
                    "provenance_policy": provenance_policy,
                    "would_fail_on_provenance": True,
                },
                indent=2,
                sort_keys=True,
            )
        )
        sys.exit(2)
    if would_fail_on_provenance:
        if not view.is_quiet:
            view.error(
                "Compile input provenance checks failed",
                "Provenance warnings are present and provenance_policy='fail'.",
            )
            view.warnings(input_provenance_warnings)
        sys.exit(2)

    build_fingerprint = None
    try:
        quiet = emit_json_report or view.is_quiet
        if not quiet:
            view.phase(
                f"Found {len(selected.records)} admitted extraction record(s) in {input_dir.name}"
            )
            if selected.excluded:
                view.status(
                    "info",
                    f"Excluded {len(selected.excluded)} preserved record(s) not admitted "
                    "by the latest extraction",
                )
        build_fingerprint = None if dry_run else compiler.fingerprint(input_dir, inputs=selected)
        with with_status("Loading extracted JSON files...", quiet=quiet):
            df, schema_info = compiler.compile_from_directory(
                input_dir,
                inputs=selected,
                apply_deduplication=not dry_run,
                allow_model=not dry_run,
            )

        if input_provenance_warnings and not emit_json_report:
            view.warnings(input_provenance_warnings)
        if df.empty and dry_run:
            if input_provenance_warnings and emit_json_report:
                click.echo(
                    json.dumps(
                        {"warnings": input_provenance_warnings, "rows": 0},
                        indent=2,
                        sort_keys=True,
                    )
                )
                return
            print_warning("No data found to compile")
            return
        if df.empty:
            print_warning("No data found to compile; publishing an empty table")

        if not emit_json_report:
            view.status(
                "info",
                f"{schema_info['type']}: {schema_info['main_array_key']} ({compiler.mode} mode)",
            )

        if dry_run:
            from contextlib import redirect_stdout
            from io import StringIO

            with redirect_stdout(StringIO()):
                export_df = (
                    df
                    if compiler.mode == "roster"
                    else compiler.deduplicator.deduplicate(df.copy())
                )
            output_frame = compiler._prepare_output_dataframe(export_df)  # noqa: SLF001 - package-internal helper
            compiler.validate_export(output_frame, schema_metadata.get_output_formats())

        if dry_run and compiler.mode == "roster":
            if emit_json_report or view.is_quiet:
                roster_report = {
                    "mode": compiler.mode,
                    "schema_type": schema_info["type"],
                    "main_array_key": schema_info["main_array_key"],
                    "rows": len(df),
                    **compiler.roster_stats,
                    **(
                        {
                            "status": "dry_run",
                            "reconciliation": compiler.reconciliation_stats,
                            "costs": compiler.reconciliation_costs,
                        }
                        if compiler.reconciliation_stats
                        else {}
                    ),
                    "warnings": input_provenance_warnings,
                    "provenance_policy": provenance_policy,
                    "would_fail_on_provenance": would_fail_on_provenance,
                }
                click.echo(json.dumps(roster_report, indent=2, sort_keys=True))
            else:
                print_info(f"Dry run: {len(df)} roster row(s); no files written.")
                if compiler.reconciliation_stats.get("pending"):
                    print_info(
                        f"Reconciliation pending: {compiler.reconciliation_stats['pending']} "
                        "target(s); no model calls or cache writes."
                    )
            return

        if dry_run:
            dedup_preview = compiler.deduplicator.preview_deduplication(df)
            preview_report = _build_dedup_preview_report(
                schema_info=schema_info,
                dedup_preview=dedup_preview,
                rows_before_dedup=len(df),
            )
            preview_report["mode"] = compiler.mode
            if input_provenance_warnings:
                preview_report["warnings"] = [
                    *(preview_report.get("warnings") or []),
                    *input_provenance_warnings,
                ]
            preview_report["fail_on_suspicious"] = fail_on_suspicious
            preview_report["would_fail_on_suspicious"] = _should_fail_on_suspicious(
                preview_report,
                fail_on_suspicious,
            )
            preview_report["provenance_policy"] = provenance_policy
            preview_report["would_fail_on_provenance"] = would_fail_on_provenance

            if emit_json_report or view.is_quiet:
                click.echo(json.dumps(preview_report, indent=2, sort_keys=True))
            else:
                view.phase("Previewing deduplication")
                preview_stats = {
                    "Schema Type": preview_report["schema_type"],
                    "Rows Before Dedup": str(preview_report["rows_before_dedup"]),
                    "Rows After Dedup": str(preview_report["rows_after_dedup"]),
                    "Duplicates Removed": str(preview_report["duplicates_removed"]),
                    "Suspicious Groups": str(preview_report["suspicious_groups_count"]),
                    "Severity Mix": ", ".join(
                        f"{severity}={count}"
                        for severity, count in preview_report[
                            "suspicious_groups_by_severity"
                        ].items()
                        if count > 0
                    )
                    or "none",
                    "Fail Threshold": preview_report["fail_on_suspicious"],
                    "Key Fields": ", ".join(preview_report["key_fields"]) or "none",
                    "Compare Columns": ", ".join(preview_report["compare_columns"]) or "none",
                }
                view.summary(preview_stats, title="Deduplication Preview")

                for warning in preview_report["warnings"]:
                    view.warning(warning)

                for index, group in enumerate(
                    preview_report["duplicate_groups"][:5],
                    start=1,
                ):
                    sample_values = (
                        ", ".join(
                            f"{field}={value}"
                            for field, value in group["sample_values"].items()
                            if value not in (None, "")  # noqa: PLR6201 - cells may be unhashable
                        )
                        or "no populated key values"
                    )
                    group_label = f"Group {index}"
                    if group.get("suspicious"):
                        group_label += f" (suspicious:{group.get('severity', 'low')})"
                    view.status(
                        "warning" if group.get("suspicious") else "info",
                        f"{group_label}: keep row {group['keep_index']}, "
                        f"drop {group['drop_indices']}",
                        sample_values,
                    )
                    view.status("info", group["note"])
                    if group.get("conflicting_columns"):
                        view.status(
                            "warning",
                            f"Conflicts: {', '.join(group['conflicting_columns'])}",
                        )

                if len(preview_report["duplicate_groups"]) > 5:
                    view.status(
                        "info",
                        f"... {len(preview_report['duplicate_groups']) - 5} "
                        "more duplicate group(s) omitted",
                    )

                view.info("Dry run complete - no CSV/Excel files were written")

            if (
                preview_report["would_fail_on_suspicious"]
                or preview_report["would_fail_on_provenance"]
            ):
                if not emit_json_report and not view.is_quiet:
                    if preview_report["would_fail_on_suspicious"]:
                        view.error(
                            "Suspicious deduplication threshold exceeded",
                            "Dry-run found suspicious groups at or above "
                            f"'{fail_on_suspicious}' severity",
                        )
                    if preview_report["would_fail_on_provenance"]:
                        view.error(
                            "Compile input provenance checks failed",
                            "Dry-run found provenance warnings while provenance_policy='fail'",
                        )
                sys.exit(2)
            return

        view.phase("Creating outputs")
        output_formats = schema_metadata.get_output_formats()
        emitted_paths, output_frame = compiler.export(
            df, output_dir, base_name, output_formats, fresh=fresh
        )
        output_column_count = len(output_frame.columns)
        csv_table = output_dir / f"{base_name}.csv"

        if "csv" in output_formats:
            csv_path = output_dir / f"{base_name}.csv"
            csv_size_mb = csv_path.stat().st_size / (1024 * 1024)

            if view.verbosity.shows_detail:
                view.success(f"CSV saved: {csv_path.name} ({csv_size_mb:.2f} MB, {len(df)} rows)")
            else:
                view.success(f"CSV saved ({len(df)} rows)")

        if "excel" in output_formats:
            excel_path = output_dir / f"{base_name}.xlsx"
            excel_size_mb = excel_path.stat().st_size / (1024 * 1024)

            if view.verbosity.shows_detail:
                view.success(
                    f"Excel saved: {excel_path.name} ({excel_size_mb:.2f} MB, {len(df)} rows)"
                )
            else:
                view.success("Excel saved (clean formatting, auto-sized columns)")

        if not get_verbosity().is_quiet:
            summary_stats = {
                "Status": compiler.status,
                "Schema Type": schema_info["type"],
                "Records": str(len(df)),
                "Columns": str(output_column_count),
                "Outputs": ", ".join(output_formats),
            }
            if compiler.duplicates_removed > 0:
                summary_stats["Duplicates Removed"] = str(compiler.duplicates_removed)
            for key, value in (compiler.roster_stats or {}).items():
                summary_stats[key.replace("_", " ").title()] = str(value)

            for key, value in compiler.reconciliation_stats.items():
                summary_stats[f"Reconciliation {key.replace('_', ' ').title()}"] = str(value)
            summary_stats.update(_reconciliation_usage_rows(compiler.reconciliation_costs))
            if compiler.reconciliation_stats.get("unresolved"):
                view.warning(
                    f"{compiler.reconciliation_stats['unresolved']} unresolved target(s); "
                    "unresolved evidence is exported as NA."
                )
            view.summary(summary_stats, title="Compilation Summary")
            view.outputs(
                {
                    (path.suffix.lstrip(".").upper() or "File"): str(path.absolute())
                    for path in emitted_paths
                }
            )
            view.next_steps(["Open the CSV/Excel to review the compiled dataset"])

        # ------------------------------------------------------------------
        # Run accounting — always written regardless of verbosity / quiet mode.
        # This is a structured record of costs, not presentation output.
        # ------------------------------------------------------------------
        compile_stats = {
            "records": len(df),
            "columns": output_column_count,
            "duplicates_removed": compiler.duplicates_removed,
            "output_formats": output_formats,
            "admission": selected.summary,
            **(compiler.roster_stats or {}),
        }
        table_sha256 = artifact_sha256(csv_table) if csv_table.is_file() else None
        manifest_path = write_compilation_run_manifest(
            output_dir=output_dir,
            schema_id=str(matched_schema),
            mode=compiler.mode,
            stats=compile_stats,
            started_at=compile_started_at,
            build_fingerprint=build_fingerprint,
            table_sha256=table_sha256,
            status=compiler.status,
            costs=compiler.reconciliation_costs or None,
            reconciliation=compiler.reconciliation_stats or None,
        )
        if manifest_path is None:
            logging.getLogger(__name__).warning(
                "Compilation manifest could not be written; accounting may be incomplete"
            )
        run_log.record_result(
            "compile",
            status=compiler.status,
            records=len(df),
            manifest=manifest_path,
            table_sha256=table_sha256,
        )

        acct_path = _refresh_compile_accounting(resolved_inputs["domain"], input_dir, output_dir)
        if acct_path is not None and not get_verbosity().is_quiet:
            view.outputs({"Accounting": str(acct_path.absolute())})

        if get_verbosity().is_quiet:
            for emitted_path in emitted_paths:
                console.print(str(emitted_path.absolute()))
            if compiler.status != "success":
                click.echo(
                    f"Compilation {compiler.status}: "
                    f"{compiler.reconciliation_stats.get('unresolved', 0)} unresolved target(s)",
                    err=True,
                )
        sys.exit(exit_code(compiler.status))

    except Exception as exc:
        manifest_path = None
        if not dry_run:
            try:
                manifest_path = write_compilation_run_manifest(
                    output_dir=output_dir,
                    schema_id=str(matched_schema),
                    mode=compiler.mode,
                    stats={},
                    started_at=compile_started_at,
                    build_fingerprint=build_fingerprint,
                    table_sha256=None,
                    status="failed",
                    costs=compiler.reconciliation_costs or None,
                    reconciliation=compiler.reconciliation_stats or None,
                )
                if manifest_path is None:
                    logging.getLogger(__name__).warning(
                        "Failed compilation manifest could not be written; "
                        "accounting may be incomplete"
                    )
            except (OSError, ValueError) as manifest_exc:
                logging.getLogger(__name__).warning(
                    "Failed compilation manifest could not be written: %s", manifest_exc
                )
            run_log.record_result("compile", status="failed", manifest=manifest_path)
            _refresh_compile_accounting(resolved_inputs["domain"], input_dir, output_dir)
        view.error("Compilation failed", str(exc))
        logging.getLogger(__name__).debug("compile failed", exc_info=True)
        sys.exit(1)
