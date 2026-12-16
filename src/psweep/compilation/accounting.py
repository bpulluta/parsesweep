"""Report retained pipeline activity and persist compilation run manifests."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, UTC
from pathlib import Path
from typing import Any

from psweep.compilation.input_provenance import list_compile_record_files
from psweep.extraction.admission import ADMITTED_DISPOSITIONS, admission_path, load_admission
from psweep.utils.file_io import atomic_json
from psweep.workspace import Workspace


_COUNTERS = {
    "attempts": "llm_calls",
    "unpriced_attempts": "unknown_cost_calls",
    "input_tokens": "total_input_tokens",
    "output_tokens": "total_output_tokens",
}
_NO_CALLS = dict.fromkeys((*_COUNTERS.values(), "total_cost_usd"), 0)
_STAGE_STATUS = {
    "success": "completed",
    "reused": "completed",
    "empty": "completed",
    "partial_failure": "completed_with_errors",
    "failed": "failed",
}


def _object(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")  # noqa: TRY004 - malformed evidence
    return value


def _read(path: Path) -> dict[str, Any]:
    def reject_constant(value: str) -> None:
        raise ValueError(f"Non-finite JSON constant: {value}")

    value = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")  # noqa: TRY004 - malformed evidence
    return value


def _count(value: Any) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("Expected a nonnegative integer count")
    return value


def _amount(value: Any) -> float | None:
    if value is not None and (
        type(value) not in {int, float} or not math.isfinite(value) or value < 0
    ):
        raise ValueError("Expected a finite nonnegative USD amount")
    return value


def _strings(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError("Expected a list of nonempty strings")
    return value


def _text(value: Any) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError("Expected a string")
    return value


def llm_accounting(costs: dict[str, Any]) -> dict[str, Any]:
    """Normalize an LLM meter; a source's zero subtotal is not necessarily priced."""
    counts = {key: _count(costs.get(source)) for key, source in _COUNTERS.items()}
    attempts, unpriced = counts["attempts"], counts["unpriced_attempts"]
    amount = _amount(costs.get("total_cost_usd"))
    if attempts == 0 and not any(
        (unpriced, amount, counts["input_tokens"], counts["output_tokens"])
    ):
        return {"cost_usd": 0, "known_cost_usd": 0, **dict.fromkeys(counts, 0)}
    if attempts is not None and (attempts == 0 or (unpriced is not None and unpriced > attempts)):
        raise ValueError("Inconsistent LLM attempt counters")
    known = (
        amount
        if amount or (unpriced is not None and attempts is not None and attempts > unpriced)
        else None
    )
    return {
        "cost_usd": known if attempts is not None and unpriced == 0 else None,
        "known_cost_usd": known,
        **counts,
    }


def _sum_observed(values: list[int | None]) -> int | None:
    observed = [value for value in values if value is not None]
    return sum(observed) if observed else None


def _rollup(parts: list[dict[str, Any]], *, incomplete: bool = False) -> dict[str, Any]:
    def count(key: str) -> int | None:
        values = [part[key] for part in parts]
        return None if incomplete or None in values else sum(values)

    def cost(key: str) -> float | None:
        # Only an actual priced attempt can provide a zero subtotal for a partial rollup.
        values = [part[key] for part in parts if part[key] is not None and part["attempts"] != 0]
        return math.fsum(values) if values else None

    complete_price = not incomplete and all(part["cost_usd"] is not None for part in parts)
    attempts = count("attempts")
    return {
        "cost_usd": (cost("cost_usd") or 0) if complete_price else None,
        "known_cost_usd": 0 if complete_price and attempts == 0 else cost("known_cost_usd"),
        "attempts": attempts,
        "unpriced_attempts": count("unpriced_attempts"),
        **{
            key: _sum_observed([part[key] for part in parts if part["attempts"] != 0])
            if attempts != 0
            else 0
            for key in ("input_tokens", "output_tokens")
        },
    }


def _meter(costs: dict[str, Any], path: Path, warnings: list[str]) -> dict[str, Any]:
    llm = llm_accounting(costs)
    if (
        llm["attempts"] is None
        or llm["unpriced_attempts"] is None
        or (llm["cost_usd"] is None and llm["unpriced_attempts"] == 0)
    ):
        warnings.append(f"llm_meter_incomplete: {path}")
    return llm


def _present(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if value is not None}


def _round_secs(value: float) -> float:
    return round(value, 3)


def collect_discovery_manifests(domain: str) -> list[Path]:
    """Canonical manifests, immutable outcome copies and the latest pointer."""
    workspace = Workspace(domain)
    runs_dir = workspace.discovered / "runs"
    paths = sorted(runs_dir.glob("*/manifest.json"))
    paths.extend(sorted(runs_dir.glob("*/outcomes/*.json")))
    latest = workspace.latest / "manifest.json"
    if latest.exists() or latest.is_symlink():
        paths.append(latest)
    return paths


def _run_fields(path: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    timing = _object(manifest.get("timing"))
    return _present(
        {
            "run_id": _text(manifest.get("run_id"))
            or (
                path.parent.name
                if path.name == "manifest.json"
                else path.name.removesuffix(".manifest.json")
            ),
            "manifest_path": str(path),
            "mode": _text(manifest.get("mode")),
            "started_at": _text(timing.get("started_at")),
            "completed_at": _text(timing.get("finished_at") or timing.get("completed_at")),
            "elapsed_seconds": _amount(timing.get("elapsed_seconds")),
        }
    )


def _discovery_run(path: Path, manifest: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    run = _run_fields(path, manifest)
    stages = _object(manifest.get("stage_summaries"))
    review = _object(stages.get("document_review"))
    costs = _object(review.get("costs"))
    if costs:
        costs = {
            **costs,
            "llm_calls": costs.get("llm_calls", costs.get("model_calls")),
            "unknown_cost_calls": costs.get("usage_unknown_calls"),
        }
    error = _object(manifest.get("error_summary"))
    error_count = _count(error.get("total_errors"))
    status = _text(manifest.get("status"))
    dry = _object(manifest.get("input")).get("dry_run") is True
    budget = _object(stages.get("attempt_budget"))
    seeker = _object(stages.get("seeker"))
    search = {
        "live_attempts": _count(budget.get("search_calls", seeker.get("queries_executed"))),
        **_present(
            {
                "provider": _text(seeker.get("provider")),
                "candidates_discovered": _count(seeker.get("candidates_discovered")),
            }
        ),
    }
    if dry or (
        (stages.get("document_review") == {} or budget.get("review_calls") == 0) and not costs
    ):
        costs = _NO_CALLS
    if dry:
        status = "dry_run_with_errors" if error_count else "dry_run"
    elif status != "reused":
        status = _STAGE_STATUS.get(status, status or "unknown")

    download = _object(stages.get("downloads"))
    return {
        **run,
        "status": status,
        "llm": _meter(costs, path, warnings),
        "search_api": search,
        **_present(
            {
                "documents_reviewed": _count(costs.get("documents_reviewed")),
                "downloads": _present(
                    {
                        key: _count(download.get(key))
                        for key in ("downloaded", "failed", "total", "total_bytes")
                    }
                )
                or None,
                "errors": {"total": error_count, "by_code": _object(error.get("by_code"))}
                if error_count
                else None,
            }
        ),
    }


def _discovery(workspace: Workspace, warnings: list[str]) -> dict[str, Any]:
    runs: dict[str, dict[str, Any]] = {}
    incomplete = False
    # A broken canonical copy need not hide a usable pointer to the same run.
    unreadable: set[str] = set()
    for path in collect_discovery_manifests(workspace.domain):
        latest = path.parent == workspace.latest
        expected_id = (
            None if latest else (path.parent.name if path.name == "manifest.json" else path.stem)
        )
        try:
            manifest = _read(path)
            run = _discovery_run(path, manifest, warnings)
            run_id = run["run_id"]
            if expected_id is not None and run_id != expected_id:
                raise ValueError("Discovery run ID disagrees with its evidence path")
        except (OSError, ValueError, OverflowError) as exc:
            warnings.append(f"discovery_manifest_parse_error: {path} — {exc}")
            if expected_id is not None:
                if expected_id not in runs:
                    unreadable.add(expected_id)
            else:
                incomplete = True
            continue
        unreadable.discard(run_id)
        if run_id in runs:
            prior = runs[run_id]
            if any(
                prior.get(key) != value for key, value in run.items() if key != "manifest_path"
            ) or (prior.keys() != run.keys()):
                warnings.append(
                    f"discovery_manifest_conflict: {path} ignored in favor of "
                    f"{prior['manifest_path']}"
                )
            continue
        runs[run_id] = run
    missing_runs = [
        path
        for path in (workspace.discovered / "runs").glob("*/")
        if path.name not in runs and not (path / "manifest.json").exists()
    ]
    warnings.extend(
        f"discovery_manifest_missing: {path / 'manifest.json'}" for path in missing_runs
    )
    if not runs and any(path.is_file() for path in workspace.curated.rglob("*")):
        incomplete = True
        warnings.append(f"discovery_history_missing: {workspace.curated}")
    ordered = _chronological(runs.values())
    search = [run["search_api"] for run in ordered]
    incomplete = incomplete or bool(unreadable or missing_runs)
    return {
        "status": ordered[-1]["status"]
        if ordered
        else "unknown"
        if incomplete
        else "not_applicable",
        "run_count": len(ordered),
        "runs": ordered,
        "llm": _rollup([run["llm"] for run in ordered], incomplete=incomplete),
        "activity": {
            "search_api": {
                "live_attempts": None
                if incomplete or any(s["live_attempts"] is None for s in search)
                else sum(s["live_attempts"] for s in search),
                "providers": sorted({s["provider"] for s in search if s.get("provider")}),
            }
        },
    }


def _current_admission(extraction_dir: Path, warnings: list[str]) -> dict[str, Any] | None:
    """Counts of the output's current admission, or None when unknown."""
    try:
        records = load_admission(extraction_dir)
        if records is None:
            return None
        admitted = [e for e in records.values() if e["disposition"] in ADMITTED_DISPOSITIONS]
        return {
            "documents_admitted": len(admitted),
            "documents_reused": sum(e["disposition"] == "reused" for e in admitted),
            "documents_failed": sum(e["disposition"] == "failed" for e in records.values()),
            "documents_deferred": sum(e["disposition"] == "deferred" for e in records.values()),
            "items_admitted": _sum_observed([_count(e.get("items")) for e in admitted])
            if admitted
            else 0,
        }
    except (ValueError, TypeError, AttributeError) as exc:
        warnings.append(f"admission_unreadable: {admission_path(extraction_dir)} — {exc}")
        return None


def _record_metrics(paths: list[Path], warnings: list[str]) -> dict[str, Any]:
    metrics = []
    for path in paths:
        try:
            record = _read(path)
            if not isinstance(record.get("payload"), dict):
                raise ValueError("Extraction record must contain an object payload")  # noqa: TRY004
            usage = _object(record.get("processing_metrics"))
            metrics.append(
                {
                    "input_tokens": _count(usage.get("input_tokens")),
                    "output_tokens": _count(usage.get("output_tokens")),
                    "cost_usd": _amount(usage.get("cost_usd")),
                    "duration_seconds": _amount(usage.get("duration_seconds")),
                }
            )
        except (OSError, ValueError, OverflowError) as exc:
            warnings.append(f"extraction_record_parse_error: {path} — {exc}")
    result = {"records": len(metrics)}
    for key in ("input_tokens", "output_tokens", "cost_usd", "duration_seconds"):
        values = [value[key] for value in metrics if value[key] is not None]
        result[key] = (
            (sum(values) if key.endswith("tokens") else math.fsum(values)) if values else None
        )
    return result


def _chronological(runs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(runs, key=lambda run: (run.get("completed_at") or "", run["manifest_path"]))


def _store_run(runs: dict[str, Any], run: dict[str, Any], warnings: list[str]) -> bool:
    """Deduplicate validated manifests; signal disagreement, not exact copies."""
    prior = runs.setdefault(run["run_id"], run)
    if prior is run:
        return False
    if {**prior, "manifest_path": run["manifest_path"]} == run:
        return False
    warnings.append(
        f"run_manifest_conflict: {run['manifest_path']} disagrees with {prior['manifest_path']}"
    )
    return True


def _extraction(extraction_dir: Path, warnings: list[str]) -> dict[str, Any]:
    runs: dict[str, Any] = {}
    incomplete = False
    manifests = sorted((extraction_dir / "run_manifests").glob("*.manifest.json"))
    current = _current_admission(extraction_dir, warnings)
    activity: dict[str, Any] = {"current_admission": current, "records_dir": str(extraction_dir)}
    for path in manifests:
        try:
            manifest = _read(path)
            run = _run_fields(path, manifest)
            lineage = _object(manifest.get("lineage"))
            costs = _object(manifest.get("costs"))
            status = _object(manifest.get("status"))
            model = _text(lineage.get("model"))
            run.update(
                **_present(
                    {
                        "provider": _text(lineage.get("provider")),
                        "schema_id": _text(lineage.get("schema_id")),
                    }
                ),
                models=sorted(set(_strings(costs.get("models")) or ([model] if model else []))),
                result=_text(status.get("result")),
                llm=_meter(costs, path, warnings),
                **_present(
                    {
                        name: _count(status.get(key))
                        for name, key in (
                            ("documents_processed", "total_processed"),
                            ("documents_succeeded", "successful"),
                            ("documents_failed", "failed"),
                            ("items", "items"),
                            ("zero_item_records", "zero_item_records"),
                        )
                    }
                ),
            )
            incomplete |= _store_run(runs, run, warnings)
        except (OSError, ValueError, OverflowError) as exc:
            warnings.append(f"extraction_manifest_parse_error: {path} — {exc}")
            incomplete = True
    if not runs:
        paths = list_compile_record_files(extraction_dir)
        if paths or admission_path(extraction_dir).exists():
            incomplete = True
            warnings.append(f"extraction_history_missing: {extraction_dir / 'run_manifests'}")
        if paths:
            activity["record_metrics"] = _record_metrics(paths, warnings)
    ordered = _chronological(runs.values())
    return {
        "status": _STAGE_STATUS.get(ordered[-1]["result"], "unknown")
        if ordered
        else "unknown"
        if incomplete
        else "not_applicable",
        "llm": _rollup([run["llm"] for run in ordered], incomplete=incomplete),
        "models": sorted({model for run in ordered for model in run["models"]}),
        "run_count": len(ordered),
        "runs": ordered,
        "activity": activity,
    }


def _receipts(workspace: Workspace, warnings: list[str]) -> tuple[dict[str, Any], bool]:
    receipts: dict[str, Any] = {}
    incomplete = False
    for path in sorted((workspace.reconciliation_cache / "attempts").glob("*.json")):
        try:
            data = _read(path)
            attempt_id = _text(data.get("attempt_id"))
            if not attempt_id or not isinstance(data.get("costs"), dict):
                raise ValueError("Receipt must contain an attempt_id and costs")
            receipt = {
                "run_id": _text(data.get("run_id")),
                "manifest_path": str(path),
                "llm": _meter(data["costs"], path, warnings),
                "models": sorted(set(_strings(data["costs"].get("models")))),
            }
            prior = receipts.setdefault(attempt_id, receipt)
            if {**prior, "manifest_path": str(path)} != receipt:
                warnings.append(
                    f"reconciliation_receipt_conflict: {path} differs from {prior['manifest_path']}"
                )
                incomplete = True
        except (OSError, ValueError, OverflowError) as exc:
            warnings.append(f"reconciliation_receipt_parse_error: {path} — {exc}")
            incomplete = True
    return receipts, incomplete


_ReceiptGroup = frozenset[tuple[str, str]]
_Aggregate = tuple[_ReceiptGroup, dict[str, Any]]


def _select_fallbacks(
    candidates: list[_Aggregate], warnings: list[str]
) -> tuple[list[_Aggregate], bool]:
    """Prefer covering groups; reject overlapping maximal groups as ambiguous."""
    groups: dict[_ReceiptGroup, list[dict[str, Any]]] = defaultdict(list)
    for ids, run in candidates:
        groups[ids].append(run)
    maximal = []
    owners: dict[tuple[str, str], list[_ReceiptGroup]] = defaultdict(list)
    conflicts = set()
    for ids in sorted(groups, key=len, reverse=True):
        # Every superset contains this least-shared member.
        member = min(ids, key=lambda key: len(owners[key]))
        if any(ids < other for other in owners[member]):
            continue
        maximal.append(ids)
        for key in ids:
            conflicts.update(owners[key])
            if owners[key]:
                conflicts.add(ids)
            owners[key].append(ids)
    selected = []
    for ids in maximal:
        runs = groups[ids]
        if ids in conflicts or any(run["llm"] != runs[0]["llm"] for run in runs[1:]):
            paths = ", ".join(run["manifest_path"] for run in runs)
            warnings.append(f"reconciliation_aggregate_overlap: cannot safely use {paths}")
        else:
            selected.append((ids, runs[0]))
    return selected, len(maximal) != len(selected)


def _compilation(workspace: Workspace, output_dir: Path, warnings: list[str]) -> dict[str, Any]:
    receipts, incomplete = _receipts(workspace, warnings)
    receipt_runs: dict[str, set[str]] = defaultdict(set)
    for attempt_id, receipt in receipts.items():
        if receipt["run_id"]:
            receipt_runs[receipt["run_id"]].add(attempt_id)
    runs: dict[str, Any] = {}
    explicit_by_run: dict[str, set[str]] = defaultdict(set)
    for path in sorted((output_dir / "run_manifests").glob("*.manifest.json")):
        try:
            manifest = _read(path)
            run = _run_fields(path, manifest)
            costs = _object(manifest.get("costs"))
            status = manifest.get("status")
            if isinstance(status, dict):
                status = status.get("result")
            costs = (
                _NO_CALLS
                if not costs
                and not manifest.get("reconciliation")
                and manifest.get("manifest_version") == "2.0.0"
                else costs
            )
            run.update(
                status=_text(status) or "unknown",
                outputs=_object(manifest.get("outputs")),
                reconciliation=_object(manifest.get("reconciliation")),
                models=sorted(set(_strings(costs.get("models")))),
                llm=_meter(costs, path, warnings),
                attempt_ids=sorted(set(_strings(costs.get("attempt_ids")))),
                resolver_run_id=_text(costs.get("run_id")),
            )
            incomplete |= _store_run(runs, run, warnings)
        except (OSError, ValueError, OverflowError) as exc:
            warnings.append(f"compile_manifest_parse_error: {path} — {exc}")
            incomplete = True
    for run in runs.values():
        if run["resolver_run_id"]:
            explicit_by_run[run["resolver_run_id"]].update(run["attempt_ids"])

    referenced: set[str] = set()
    candidates = []
    anonymous = []
    for run in runs.values():
        resolver = run.pop("resolver_run_id")
        ids = set(run.pop("attempt_ids"))
        explicit = bool(ids)
        if not ids and resolver:
            ids = receipt_runs[resolver] | explicit_by_run[resolver]
        if not ids and run["llm"]["attempts"] == 0:
            continue
        present = ids & receipts.keys()
        referenced.update(present)
        from_receipts = _rollup([receipts[attempt]["llm"] for attempt in present])
        expected = run["llm"]["attempts"]
        measured = from_receipts["attempts"]
        if present:
            run["receipt_paths"] = sorted(receipts[key]["manifest_path"] for key in present)
        if ids and ids == present and (explicit or (measured is not None and measured == expected)):
            if expected is not None and measured is not None and expected != measured:
                warnings.append(
                    f"reconciliation_attempt_count_conflict: {run['manifest_path']} "
                    "disagrees with receipt evidence"
                )
                incomplete = True
            run["llm"] = from_receipts
            run["models"] = sorted(
                {model for attempt in present for model in receipts[attempt]["models"]}
            )
            continue
        min_calls = measured + len(ids - present) if measured is not None else None
        receipt_cost = from_receipts["known_cost_usd"]
        manifest_cost = run["llm"]["known_cost_usd"]
        cost_conflict = (
            receipt_cost is not None
            and receipt_cost > (manifest_cost or 0)
            and (not math.isclose(receipt_cost, manifest_cost or 0))
        )
        if ids and (expected is None or min_calls is None or expected < min_calls or cost_conflict):
            warnings.append(
                f"reconciliation_aggregate_incomplete: {run['manifest_path']} "
                "cannot cover receipt evidence"
            )
            incomplete = True
            continue
        # A group with missing IDs can still cover the receipts attributed to this resolver.
        keys = {("attempt", attempt) for attempt in ids}
        if not explicit and resolver and (not ids or ids == present):
            keys.add(("resolver", resolver))
        if not keys:
            anonymous.append(run)
            continue
        candidates.append((frozenset(keys), run))

    selected, unresolvable = _select_fallbacks(candidates, warnings)
    incomplete |= unresolvable
    suppressed = {value for ids, _ in selected for kind, value in ids if kind == "attempt"}
    # Without an identity an aggregate is safe only when there is nothing else to overlap.
    if len(anonymous) == 1 and not receipts and not candidates:
        selected.append((frozenset(), anonymous[0]))
    elif anonymous:
        incomplete = True
        warnings.extend(
            "reconciliation_aggregate_overlap: no attempt or resolver identity in "
            f"{run['manifest_path']}"
            for run in anonymous
        )
    unpublished = [
        {
            "receipt_path": receipt["manifest_path"],
            "attempt_id": key,
            "run_id": receipt["run_id"],
            "llm": receipt["llm"],
        }
        for key, receipt in receipts.items()
        if key not in referenced
    ]
    parts = [run["llm"] for _, run in selected]
    parts.extend(receipt["llm"] for key, receipt in receipts.items() if key not in suppressed)
    if not runs and any(
        path.is_file() for pattern in ("*.csv", "*.xlsx") for path in output_dir.glob(pattern)
    ):
        incomplete = True
        warnings.append(f"compilation_history_missing: {output_dir / 'run_manifests'}")
    ordered = _chronological(runs.values())
    # Failed exports record empty outputs; a failed result may still have exported
    # a table before returning a nonzero pipeline status.
    published = next((run for run in reversed(ordered) if run["outputs"]), None)
    return {
        "status": ordered[-1]["status"]
        if ordered
        else "unknown"
        if incomplete or receipts
        else "not_applicable",
        "llm": _rollup(parts, incomplete=incomplete),
        "models": sorted(
            {model for item in (*ordered, *receipts.values()) for model in item["models"]}
        ),
        "run_count": len(ordered),
        "runs": ordered,
        "activity": {
            "output_dir": str(output_dir),
            "latest_published": {
                key: published[key] for key in ("run_id", "manifest_path", "outputs")
            }
            if published
            else None,
            "latest_reconciliation": ordered[-1]["reconciliation"] if ordered else None,
            "unpublished_receipts": len(unpublished),
            **({"unpublished_receipt_sources": unpublished} if unpublished else {}),
        },
    }


def build_pipeline_accounting(
    *, domain: str, extraction_dir: Path, output_dir: Path
) -> dict[str, Any]:
    """Build a non-invoice snapshot of retained evidence, without running any stage."""
    workspace = Workspace(domain)
    warnings: list[str] = []
    stages = {
        "discovery": _discovery(workspace, warnings),
        "extraction": _extraction(extraction_dir, warnings),
        "compilation": _compilation(workspace, output_dir, warnings),
    }
    discovery_times = [
        r["completed_at"] for r in stages["discovery"]["runs"] if "completed_at" in r
    ]
    extraction_times = [
        r["completed_at"] for r in stages["extraction"]["runs"] if "completed_at" in r
    ]
    if discovery_times and extraction_times:
        try:
            age = datetime.fromisoformat(min(extraction_times)) - datetime.fromisoformat(
                max(discovery_times)
            )
            hours = age.total_seconds() / 3600
            if hours > 24:
                warnings.append(
                    f"stale_discovery: discovery completed {hours:.0f}h "
                    "before earliest extraction run"
                )
        except (ValueError, TypeError):
            pass
    return {
        "accounting_version": "4.0.0",
        "domain": domain,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "summary": {"llm": _rollup([stage["llm"] for stage in stages.values()])},
        "stages": stages,
        **({"warnings": warnings} if warnings else {}),
    }


def write_compilation_run_manifest(
    *,
    output_dir: Path,
    schema_id: str,
    mode: str,
    stats: dict[str, Any],
    started_at: datetime,
    build_fingerprint: str | None,
    table_sha256: str | None,
    status: str = "success",
    costs: dict[str, Any] | None = None,
    reconciliation: dict[str, Any] | None = None,
) -> Path | None:
    """Persist one immutable compilation result and any current-run model usage."""
    from psweep.security import validate_protected_paths

    validate_protected_paths({"output_dir": output_dir})
    run_manifest_dir = output_dir / "run_manifests"
    run_manifest_dir.mkdir(parents=True, exist_ok=True)

    completed_at = datetime.now(UTC)
    stamp = completed_at.strftime("%Y%m%dT%H%M%S%fZ")
    manifest = {
        "manifest_version": "2.0.0",
        "run_id": f"compile://{stamp}",
        "mode": mode,
        "status": {"result": status},
        "timing": {
            "started_at": started_at.isoformat().replace("+00:00", "Z"),
            "finished_at": completed_at.isoformat().replace("+00:00", "Z"),
            "elapsed_seconds": _round_secs((completed_at - started_at).total_seconds()),
        },
        "lineage": {
            "schema_id": schema_id,
            "build_fingerprint": build_fingerprint,
            "table_sha256": table_sha256,
        },
        "outputs": stats,
    }
    if costs is not None:
        manifest["costs"] = costs
    if reconciliation is not None:
        manifest["reconciliation"] = reconciliation
    manifest_path = run_manifest_dir / f"{stamp}.manifest.json"
    try:
        atomic_json(manifest_path, manifest)
    except OSError:
        return None
    return manifest_path


def latest_compilation_manifest(output_dir: Path) -> dict[str, Any] | None:
    """The newest compilation run manifest (stamped file names sort chronologically)."""
    paths = sorted((Path(output_dir) / "run_manifests").glob("*.manifest.json"))
    if not paths:
        return None
    try:
        manifest = json.loads(paths[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None
