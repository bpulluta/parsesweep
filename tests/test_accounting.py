"""Tests for the extracted compilation accounting core module.

These exercise the accounting logic directly (no CLI), which is now possible
because it lives in :mod:`psweep.compilation.accounting`.
"""

import json
from pathlib import Path

from psweep.compilation.accounting import (
    build_pipeline_accounting,
    collect_discovery_manifests,
    latest_compilation_manifest,
    write_compilation_run_manifest,
)
from psweep.workspace import Workspace
from datetime import datetime, UTC


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_collect_discovery_manifests_reads_workspace_runs_and_latest(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    discovered = Workspace("widgets").discovered
    run_manifest = discovered / "runs" / "r1" / "manifest.json"
    latest_manifest = discovered / "latest" / "manifest.json"
    _write_json(run_manifest, {"run_id": "r1"})
    _write_json(latest_manifest, {"run_id": "r1-latest"})
    _write_json(Workspace("other").discovered / "runs" / "x" / "manifest.json", {})

    assert collect_discovery_manifests("widgets") == [run_manifest, latest_manifest]


def test_build_pipeline_accounting_from_extraction_run_manifest(monkeypatch, tmp_path):
    """Stage metadata and measured usage survive pipeline accounting."""
    monkeypatch.chdir(tmp_path)
    domain = "widgets"
    extraction_dir = Workspace(domain).extracted
    output_dir = Workspace(domain).compiled
    output_dir.mkdir(parents=True, exist_ok=True)

    _write_json(
        extraction_dir / "run_manifests" / "abc.manifest.json",
        {
            "run_id": "run://abc",
            "mode": "rows",
            "costs": {
                "total_cost_usd": 0.5,
                "total_input_tokens": 100,
                "total_output_tokens": 50,
                "documents_billed": 2,
                "llm_calls": 2,
                "unknown_cost_calls": 0,
            },
            "lineage": {
                "model": "gpt-x",
                "provider": "azure",
                "schema_id": "config/widgets/schema.json",
            },
            "timing": {
                "started_at": "2026-01-01T00:00:00Z",
                "finished_at": "2026-01-01T00:01:00Z",
                "elapsed_seconds": 60,
            },
        },
    )

    accounting = build_pipeline_accounting(
        domain=domain,
        extraction_dir=extraction_dir,
        output_dir=output_dir,
    )

    assert accounting["accounting_version"] == "4.0.0"
    assert accounting["domain"] == domain
    assert accounting["summary"]["llm"] == {
        "cost_usd": 0.5,
        "known_cost_usd": 0.5,
        "attempts": 2,
        "unpriced_attempts": 0,
        "input_tokens": 100,
        "output_tokens": 50,
    }
    ext = accounting["stages"]["extraction"]
    assert ext["runs"][0]["provider"] == "azure"
    assert ext["llm"] == ext["runs"][0]["llm"]
    assert accounting["stages"]["discovery"]["status"] == "not_applicable"


def test_discovery_unknown_cost_calls_are_in_run_summary(monkeypatch, tmp_path):
    """Unpriced discovery calls must affect the run-wide cost scope."""
    monkeypatch.chdir(tmp_path)
    domain = "widgets"
    workspace = Workspace(domain)
    _write_json(
        workspace.discovered / "runs/r1/manifest.json",
        {
            "run_id": "r1",
            "stage_summaries": {
                "document_review": {
                    "costs": {
                        "llm_calls": 2,
                        "total_cost_usd": 0.0,
                        "usage_unknown_calls": 2,
                    }
                }
            },
        },
    )
    _write_json(
        workspace.extracted / "run_manifests/r1.manifest.json",
        {
            "run_id": "run://r1",
            "costs": {
                "total_cost_usd": 0.2,
                "total_input_tokens": 100,
                "total_output_tokens": 50,
                "llm_calls": 3,
                "unknown_cost_calls": 0,
                "documents_billed": 1,
            },
            "lineage": {"model": "gpt-x", "provider": "openai"},
        },
    )

    accounting = build_pipeline_accounting(
        domain=domain,
        extraction_dir=workspace.extracted,
        output_dir=workspace.compiled,
    )

    disc = accounting["stages"]["discovery"]
    assert disc["llm"] == disc["runs"][0]["llm"]
    assert disc["llm"]["unpriced_attempts"] == 2
    assert disc["llm"]["known_cost_usd"] is None
    assert accounting["summary"]["llm"]["unpriced_attempts"] == 2
    assert accounting["summary"]["llm"]["cost_usd"] is None
    assert accounting["summary"]["llm"]["known_cost_usd"] == 0.2
    assert accounting["summary"]["llm"]["attempts"] == 5


def test_accounting_uses_discovery_contract_dry_run_flag(
    monkeypatch,
    tmp_path,
):
    """Status migrations cannot turn a dry-run into acquisition."""
    monkeypatch.chdir(tmp_path)
    _write_json(
        Workspace("widgets").discovered / "runs/r1/manifest.json",
        {
            "run_id": "r1",
            "status": "dry_run",
            "input": {"dry_run": True},
            "stage_summaries": {"seeker": {"queries_executed": 1}},
        },
    )
    accounting = build_pipeline_accounting(
        domain="widgets",
        extraction_dir=Workspace("widgets").extracted,
        output_dir=Workspace("widgets").compiled,
    )
    assert accounting["stages"]["discovery"]["runs"][0]["status"] == "dry_run"


def test_write_compilation_run_manifest_roundtrip(tmp_path):
    started_at = datetime.now(UTC)
    stats = {"records": 3, "columns": 6, "roster_targets": 3, "conflicts": 1}
    manifest_path = write_compilation_run_manifest(
        output_dir=tmp_path,
        schema_id="config/widgets/schema.json",
        mode="roster",
        stats=stats,
        started_at=started_at,
        build_fingerprint="f" * 64,
        table_sha256="t" * 64,
    )
    assert manifest_path is not None
    assert manifest_path.parent == tmp_path / "run_manifests"
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved["manifest_version"] == "2.0.0"
    assert saved["mode"] == "roster"
    assert saved["outputs"] == stats
    assert "costs" not in saved
    assert saved["lineage"]["build_fingerprint"] == "f" * 64
    assert saved["lineage"]["table_sha256"] == "t" * 64
    assert latest_compilation_manifest(tmp_path) == saved
    assert latest_compilation_manifest(tmp_path / "missing") is None

    accounting = build_pipeline_accounting(
        domain="widgets",
        extraction_dir=tmp_path / "missing",
        output_dir=tmp_path,
    )
    stage = accounting["stages"]["compilation"]
    assert stage["activity"]["latest_published"]["outputs"]["conflicts"] == 1
    assert stage["runs"][0]["mode"] == "roster"
    assert stage["runs"][0]["outputs"]["roster_targets"] == 3
    assert stage["llm"]["attempts"] == 0


def test_extraction_stage_names_every_model_that_spent(monkeypatch, tmp_path):
    """Transcription spend is named beside the extraction model."""
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    runs = workspace.extracted / "run_manifests"
    for run_id, models in (("a", ["gemini-3.5-flash", "gpt-x"]), ("b", [])):
        _write_json(
            runs / f"{run_id}.manifest.json",
            {
                "run_id": run_id,
                "costs": {"total_cost_usd": 0.5, "models": models},
                "lineage": {"model": "gpt-x", "provider": "openai"},
                "timing": {"finished_at": f"2026-01-01T00:0{len(models)}:00Z"},
            },
        )
    accounting = build_pipeline_accounting(
        domain="widgets",
        extraction_dir=workspace.extracted,
        output_dir=workspace.compiled,
    )
    stage = accounting["stages"]["extraction"]
    assert stage["models"] == ["gemini-3.5-flash", "gpt-x"]
    assert [run["models"] for run in stage["runs"]] == [
        ["gpt-x"],
        ["gemini-3.5-flash", "gpt-x"],
    ]


def _usage(cost=0.2, **overrides):
    return {
        "total_cost_usd": cost,
        "total_input_tokens": 100,
        "total_output_tokens": 10,
        "llm_calls": 1,
        "unknown_cost_calls": 0,
        "models": ["resolver-model"],
        **overrides,
    }


def _compile_manifest(output, costs, *, status="success", reconciliation=None):
    return write_compilation_run_manifest(
        output_dir=output,
        schema_id="schema.json",
        mode="roster",
        stats={"records": 2},
        started_at=datetime.now(UTC),
        build_fingerprint="fingerprint",
        table_sha256="table",
        status=status,
        costs=costs,
        reconciliation=reconciliation,
    )


def _receipt(workspace, attempt_id, costs, *, run_id="resolver-run"):
    _write_json(
        workspace.reconciliation_cache / "attempts" / f"{attempt_id}.json",
        {
            "attempt_id": attempt_id,
            "run_id": run_id,
            "costs": costs,
            "completed_at": "2026-01-01T00:00:00Z",
        },
    )


def test_compilation_manifest_status_usage_and_summary(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    stats = {"targets": 2, "resolved": 1, "unresolved": 1, "cached": 0, "pending": 0}
    costs = _usage()
    _compile_manifest(workspace.compiled, costs, status="partial_failure", reconciliation=stats)
    manifest = latest_compilation_manifest(workspace.compiled)
    assert manifest["status"] == {"result": "partial_failure"}
    assert manifest["costs"] == costs
    assert manifest["reconciliation"] == stats
    accounting = build_pipeline_accounting(
        domain=workspace.domain,
        extraction_dir=workspace.extracted,
        output_dir=workspace.compiled,
    )
    assert accounting["summary"]["llm"]["cost_usd"] == 0.2
    assert accounting["summary"]["llm"]["attempts"] == 1
    assert accounting["summary"]["llm"]["input_tokens"] == 100
    stage = accounting["stages"]["compilation"]
    assert stage["status"] == "partial_failure"
    assert stage["llm"] == stage["runs"][0]["llm"]
    assert stage["activity"]["latest_reconciliation"] == stats


def test_receipts_deduplicate_manifest_and_preserve_export_abort_spend(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    _receipt(workspace, "a", _usage())
    # A duplicate file for the same actual attempt is not a second call.
    _write_json(
        workspace.reconciliation_cache / "attempts" / "duplicate.json",
        {"attempt_id": "a", "run_id": "resolver-run", "costs": _usage()},
    )
    _receipt(workspace, "aborted", _usage(0.3), run_id="aborted-run")
    # Prefer durable receipts over a manifest describing those same calls.
    _compile_manifest(workspace.compiled, _usage(9, attempt_ids=["a"], run_id="resolver-run"))
    # A subsequent cache hit incurs no new calls or spend.
    _compile_manifest(
        workspace.compiled,
        _usage(
            0,
            total_input_tokens=0,
            total_output_tokens=0,
            llm_calls=0,
            models=[],
            attempt_ids=[],
            run_id="cache-run",
        ),
    )
    accounting = build_pipeline_accounting(
        domain=workspace.domain,
        extraction_dir=workspace.extracted,
        output_dir=workspace.compiled,
    )
    assert accounting["summary"]["llm"]["cost_usd"] == 0.5
    assert accounting["summary"]["llm"]["attempts"] == 2
    assert accounting["summary"]["llm"]["output_tokens"] == 20
    assert accounting["stages"]["compilation"]["activity"]["unpublished_receipts"] == 1


def test_missing_receipt_uses_manifest_without_double_counting_present_receipt(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    _receipt(workspace, "a", _usage())
    _compile_manifest(workspace.compiled, _usage(0.4, llm_calls=2, attempt_ids=["a", "b"]))
    accounting = build_pipeline_accounting(
        domain=workspace.domain,
        extraction_dir=workspace.extracted,
        output_dir=workspace.compiled,
    )
    assert accounting["summary"]["llm"]["cost_usd"] == 0.4
    assert accounting["summary"]["llm"]["attempts"] == 2
    assert accounting["stages"]["compilation"]["activity"]["unpublished_receipts"] == 0


def test_orphan_unknown_price_usage_is_not_reported_as_free(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    _receipt(workspace, "unknown", _usage(0, unknown_cost_calls=1))
    _write_json(workspace.reconciliation_cache / "attempts" / "bad.json", {"costs": {}})
    accounting = build_pipeline_accounting(
        domain=workspace.domain,
        extraction_dir=workspace.extracted,
        output_dir=workspace.compiled,
    )
    llm = accounting["summary"]["llm"]
    assert llm["attempts"] is None
    assert llm["unpriced_attempts"] is None
    assert llm["cost_usd"] is None
    assert llm["known_cost_usd"] is None
    assert accounting["warnings"][0].startswith("reconciliation_receipt_parse_error:")


def test_receipt_matching_by_run_id_and_duplicate_manifests(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    _receipt(workspace, "a", _usage())
    path = _compile_manifest(workspace.compiled, _usage(9, run_id="resolver-run"))
    saved = json.loads(path.read_text())
    _write_json(workspace.compiled / "run_manifests" / "duplicate.manifest.json", saved)
    # Distinct export run manifests cannot recount an existing provider attempt.
    _compile_manifest(workspace.compiled, _usage(9, attempt_ids=["a"], run_id="resolver-run"))
    accounting = build_pipeline_accounting(
        domain=workspace.domain,
        extraction_dir=workspace.extracted,
        output_dir=workspace.compiled,
    )
    assert accounting["summary"]["llm"]["cost_usd"] == 0.2
    assert accounting["summary"]["llm"]["attempts"] == 1
    assert accounting["stages"]["compilation"]["run_count"] == 2


def _extraction_run(extraction_dir, run_id, finished, result, *, processed, ok, billed, items):
    _write_json(
        extraction_dir / "run_manifests" / f"{run_id}.manifest.json",
        {
            "run_id": f"run://{run_id}",
            "costs": {
                "total_cost_usd": 0.6,
                "documents_billed": billed,
                "llm_calls": billed,
                "unknown_cost_calls": 0,
            },
            "lineage": {"model": "gpt-x", "provider": "azure", "schema_id": "s.json"},
            "timing": {"started_at": finished, "finished_at": finished},
            "status": {
                "result": result,
                "total_processed": processed,
                "successful": ok,
                "failed": processed - ok,
                "items": items,
                "zero_item_records": 1 if ok and not items else 0,
            },
        },
    )


def test_accounting_reports_outcomes_not_billed_attempts_as_successes(monkeypatch, tmp_path):
    """Six billed attempts, one valid zero-item record, five failures."""
    monkeypatch.chdir(tmp_path)
    extraction_dir = Workspace("widgets").extracted
    _extraction_run(
        extraction_dir,
        "r1",
        "2026-01-01T00:00:00Z",
        "partial_failure",
        processed=6,
        ok=1,
        billed=6,
        items=0,
    )
    _write_json(
        extraction_dir / "run_manifests" / "current_admission.json",
        {
            "admission_version": "2.0.0",
            "run_id": "run://r1",
            "records": {
                "g.json": {
                    "disposition": "new",
                    "record_sha256": "0" * 64,
                    "source_sha256": "1" * 64,
                    "input_fingerprint": "2" * 64,
                    "items": 0,
                },
                **{f"f{i}.json": {"disposition": "failed"} for i in range(5)},
            },
        },
    )
    accounting = build_pipeline_accounting(
        domain="widgets",
        extraction_dir=extraction_dir,
        output_dir=Workspace("widgets").compiled,
    )
    assert accounting["accounting_version"] == "4.0.0"
    summary, stage = accounting["summary"], accounting["stages"]["extraction"]
    assert "documents_billed" not in summary
    current = stage["activity"]["current_admission"]
    assert (current["documents_admitted"], current["documents_failed"]) == (1, 5)
    assert current["items_admitted"] == 0
    assert summary["llm"]["attempts"] == 6
    assert stage["status"] == "completed_with_errors"
    assert stage["runs"][0]["documents_succeeded"] == 1
    assert stage["runs"][0]["documents_failed"] == 5


def test_accounting_status_follows_the_latest_run_and_unknown_is_not_success(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    extraction_dir = Workspace("widgets").extracted
    _extraction_run(
        extraction_dir, "r1", "2026-01-01T00:00:00Z", "failed", processed=2, ok=0, billed=2, items=0
    )
    _extraction_run(
        extraction_dir,
        "r2",
        "2026-01-02T00:00:00Z",
        "success",
        processed=2,
        ok=2,
        billed=2,
        items=4,
    )
    accounting = build_pipeline_accounting(
        domain="widgets",
        extraction_dir=extraction_dir,
        output_dir=Workspace("widgets").compiled,
    )
    assert accounting["stages"]["extraction"]["status"] == "completed"
    assert accounting["summary"]["llm"]["attempts"] == 4
    assert accounting["stages"]["extraction"]["activity"]["current_admission"] is None
    legacy = Workspace("legacy").extracted
    _write_json(
        legacy / "run_manifests" / "x.manifest.json",
        {"run_id": "run://x", "costs": {"documents_billed": 1}},
    )
    stage = build_pipeline_accounting(
        domain="legacy",
        extraction_dir=legacy,
        output_dir=Workspace("legacy").compiled,
    )["stages"]["extraction"]
    assert stage["status"] == "unknown"


def _report(workspace):
    return build_pipeline_accounting(
        domain=workspace.domain, extraction_dir=workspace.extracted, output_dir=workspace.compiled
    )


def test_pilot_shape_keeps_only_known_subtotal(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    _write_json(
        ws.discovered / "runs/a/manifest.json",
        {
            "run_id": "a",
            "status": "success",
            "stage_summaries": {
                "attempt_budget": {"search_calls": 0},
                "seeker": {"queries_executed": 9},
                "document_review": {
                    "costs": {
                        "llm_calls": 28,
                        "usage_unknown_calls": 3,
                        "total_cost_usd": 0.029401,
                        "total_input_tokens": 185725,
                        "total_output_tokens": 37371,
                    }
                },
            },
        },
    )
    _write_json(
        ws.extracted / "run_manifests/e.manifest.json",
        {
            "run_id": "e",
            "status": {"result": "failed"},
            "costs": _usage(
                0,
                llm_calls=16,
                unknown_cost_calls=16,
                total_input_tokens=128002,
                total_output_tokens=33917,
            ),
        },
    )
    _compile_manifest(
        ws.compiled,
        _usage(
            0,
            llm_calls=5,
            unknown_cost_calls=5,
            total_input_tokens=41610,
            total_output_tokens=11982,
        ),
    )
    report = _report(ws)
    assert report["summary"]["llm"] == {
        "cost_usd": None,
        "known_cost_usd": 0.029401,
        "attempts": 49,
        "unpriced_attempts": 24,
        "input_tokens": 355337,
        "output_tokens": 83270,
    }
    assert report["stages"]["discovery"]["activity"]["search_api"]["live_attempts"] == 0
    assert "documents_reviewed" not in report["stages"]["discovery"]["runs"][0]
    for name in ("extraction", "compilation"):
        stage = report["stages"][name]
        assert stage["llm"] == stage["runs"][0]["llm"]
        assert stage["llm"]["known_cost_usd"] is None


def test_standalone_records_do_not_establish_attempt_counts_or_outcomes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    _write_json(
        ws.extracted / "document.json",
        {
            "payload": {},
            "processing_metrics": {
                "input_tokens": 50,
                "cost_usd": None,
            },
        },
    )
    report = _report(ws)
    stage = report["stages"]["extraction"]
    assert stage["status"] == "unknown"
    assert stage["llm"]["attempts"] is None
    assert stage["llm"]["cost_usd"] is None
    assert stage["activity"]["record_metrics"]["input_tokens"] == 50
    assert report["summary"]["llm"]["cost_usd"] is None


def test_canonical_discovery_disagreement_and_readable_pointer_fallback(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    canonical = ws.discovered / "runs/a/manifest.json"
    pointer = ws.latest / "manifest.json"
    for path, calls in [(canonical, 1), (pointer, 2)]:
        _write_json(
            path,
            {
                "run_id": "a",
                "stage_summaries": {
                    "document_review": {
                        "costs": {**_usage(1e-9, llm_calls=calls), "usage_unknown_calls": 0}
                    }
                },
            },
        )
    report = _report(ws)
    stage = report["stages"]["discovery"]
    assert stage["llm"]["attempts"] == 1
    assert stage["llm"]["cost_usd"] == 1e-9
    assert stage["runs"][0]["manifest_path"] == str(canonical)
    assert report["warnings"]
    canonical.write_text('{"run_id":"a","stage_summaries":42}')
    stage = _report(ws)["stages"]["discovery"]
    assert stage["llm"]["attempts"] == 2
    assert stage["runs"][0]["manifest_path"] == str(pointer)


def test_covering_aggregate_supersedes_receipts_in_either_order(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for domain, reverse in [("first", False), ("second", True)]:
        ws = Workspace(domain)
        _receipt(ws, "a", _usage(0.2))
        groups = [_usage(0.2, attempt_ids=["a"]), _usage(0.5, llm_calls=2, attempt_ids=["a", "b"])]
        for group in groups[::-1] if reverse else groups:
            _compile_manifest(ws.compiled, group)
        stage = _report(ws)["stages"]["compilation"]
        assert stage["llm"]["cost_usd"] == 0.5
        assert stage["llm"]["attempts"] == 2


def test_incomparable_groups_keep_receipt_subtotal_and_warn(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    _receipt(ws, "a", _usage(0.2))
    _compile_manifest(ws.compiled, _usage(0.5, llm_calls=2, attempt_ids=["a", "b"]))
    _compile_manifest(ws.compiled, _usage(0.6, llm_calls=2, attempt_ids=["a", "c"]))
    report = _report(ws)
    assert report["summary"]["llm"]["cost_usd"] is None
    assert report["summary"]["llm"]["known_cost_usd"] == 0.2
    assert any("overlap" in warning for warning in report["warnings"])


def test_run_id_match_compares_physical_attempts_not_receipt_count(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    _receipt(ws, "a", _usage(0.2, llm_calls=2))
    _compile_manifest(ws.compiled, _usage(0.2, llm_calls=2, run_id="resolver-run"))
    assert _report(ws)["summary"]["llm"]["attempts"] == 2
    other = Workspace("other")
    _receipt(other, "a", _usage(0.2, llm_calls=2))
    _compile_manifest(other.compiled, _usage(0.3, llm_calls=3, run_id="resolver-run"))
    assert _report(other)["summary"]["llm"]["attempts"] == 3


def test_priced_zero_differs_from_no_calls(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    _compile_manifest(ws.compiled, _usage(0))
    _compile_manifest(ws.compiled, None)
    stage = _report(ws)["stages"]["compilation"]
    assert [(run["llm"]["cost_usd"], run["llm"]["attempts"]) for run in stage["runs"]] == [
        (0, 1),
        (0, 0),
    ]


def test_discovery_cache_only_outcome_is_read_without_inventing_cost(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    _write_json(
        ws.discovered / "runs/reused/outcomes/reused.json",
        {
            "run_id": "reused",
            "status": "reused",
            "stage_summaries": {
                "attempt_budget": {"review_calls": 0, "search_calls": 0},
                "document_review": {"costs": {}},
            },
        },
    )
    stage = _report(ws)["stages"]["discovery"]
    assert stage["status"] == "reused"
    assert (stage["llm"]["attempts"], stage["llm"]["cost_usd"]) == (0, 0)
    assert stage["activity"]["search_api"]["live_attempts"] == 0


def test_multiple_missing_receipts_do_not_replace_a_larger_individual_cost(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    ws = Workspace("widgets")
    _receipt(ws, "a", _usage(0.5))
    _compile_manifest(ws.compiled, _usage(0.4, llm_calls=3, attempt_ids=["a", "b", "c"]))
    report = _report(ws)
    assert report["summary"]["llm"]["known_cost_usd"] == 0.5
    assert report["summary"]["llm"]["cost_usd"] is None
    assert any("cannot cover receipt evidence" in warning for warning in report["warnings"])
