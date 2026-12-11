"""Read-only operator projection of effective discovery publication."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any


_DEFAULT_SOURCE_LIMIT = 87


def _json_value(value: object) -> object:
    if not isinstance(value, str) or not value:
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("Published discovery index contains malformed JSON evidence") from exc


def _value(record: dict[str, Any], key: str) -> object:
    return _json_value(record.get(key))


def _record_key(record: dict[str, Any], default_run_id: str = "") -> tuple[str, str, str]:
    return (
        str(record.get("run_id") or default_run_id),
        str(record.get("target_id") or ""),
        str(record.get("relative_path") or record.get("url") or record.get("source_url") or ""),
    )


def _is_selected(value: object) -> bool:
    return value is True or str(value).strip().lower() in {"true", "1", "yes"}


def _label(record: dict[str, Any]) -> str:
    return str(record.get("target_label") or record.get("target_id") or "_shared")


def _field_support(record: dict[str, Any]) -> dict[str, str]:
    if not _is_selected(record.get("review_is_primary")):
        return {}
    evidence = _value(record, "review_evidence")
    coverage = evidence.get("coverage") if isinstance(evidence, dict) else None
    if not isinstance(coverage, dict):
        return {}
    return {
        field: support["quote"].strip()
        for field, support in coverage.items()
        if isinstance(field, str)
        and isinstance(support, dict)
        and isinstance(support.get("quote"), str)
        and support["quote"].strip()
    }


def _field_locator(record: dict[str, Any], field: str) -> str:
    evidence = _value(record, "review_evidence")
    coverage = evidence.get("coverage") if isinstance(evidence, dict) else None
    support = coverage.get(field) if isinstance(coverage, dict) else None
    if not isinstance(support, dict):
        return ""
    locator_fields = (
        "locator",
        "page",
        "page_number",
        "page_label",
        "section",
        "row",
        "slide",
        "line",
    )
    return ", ".join(
        f"{name} {support[name]}"
        for name in locator_fields
        if support.get(name) is not None and support.get(name)
    )


def _matches(
    record: dict[str, Any],
    *,
    target: str | None,
    field: str | None,
    source: str | None,
) -> bool:
    label = _label(record)
    if target and not any(
        target.casefold() in candidate.casefold()
        for candidate in (label, str(record.get("target_id") or ""))
    ):
        return False
    if field and field not in _field_support(record):
        return False
    if source:
        source_text = " ".join(
            str(record.get(key) or "") for key in ("url", "source_url", "path", "relative_path")
        )
        if source.casefold() not in source_text.casefold():
            return False
    return True


def _read_published(index_path: Path) -> list[dict[str, Any]]:
    with index_path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if not {"run_id", "relative_path", "curated_selected"}.issubset(reader.fieldnames or ()):
            raise ValueError(f"Published download index has an unsupported format: {index_path}")
        return [
            row
            for row in reader
            if row.get("run_id")
            and row.get("relative_path")
            and _is_selected(row.get("curated_selected"))
        ]


def _run_contract(
    domain_dir: Path, run_id: str, current_manifest: dict[str, Any]
) -> dict[str, Any]:
    if run_id == str(current_manifest.get("run_id") or ""):
        manifest = current_manifest
    else:
        manifest_path = domain_dir / "runs" / run_id / "manifest.json"
        if not manifest_path.is_file():
            return {}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    summaries = manifest.get("stage_summaries")
    operator = summaries.get("operator_view") if isinstance(summaries, dict) else None
    return operator if isinstance(operator, dict) else {}


def _contract_matches(source_contract: dict[str, Any], current_contract: dict[str, Any]) -> bool:
    fields = current_contract.get("coverage_fields")
    if not isinstance(fields, list) or not fields:
        return False
    return source_contract.get("coverage_fields") == fields and source_contract.get(
        "coverage_descriptions"
    ) == current_contract.get("coverage_descriptions")


def _audit_line(position: int, record: dict[str, Any], run_id: str, ledger_rows: set[str]) -> str:
    """One manifest record with its reason and where to audit or edit it."""
    reason = (
        record.get("error")
        or record.get("review_error")
        or record.get("eligibility_reason")
        or record.get("reason")
        or record.get("status")
        or "pending review"
    )
    path = str(record.get("path") or "")
    original = (
        "original bytes available"
        if path and Path(path).is_file()
        else "original bytes unavailable"
    )
    decision = record.get("human_decision")
    override = f"manual {decision} · " if decision in {"keep", "reject"} else ""
    relative_path = str(record.get("relative_path") or "")
    pointer = (
        f"ledger row {relative_path}"
        if relative_path and relative_path in ledger_rows
        else f"manifest downloads[{position}]"
    )
    return (
        f"- {_label(record)} · {override}{record.get('status') or 'pending'} · "
        f"{record.get('url') or record.get('source_url') or 'source URL unavailable'} · "
        f"{reason} · {original} · run {run_id} · {pointer}"
    )


def render_operator_view(
    manifest_path: Path,
    *,
    target: str | None = None,
    field: str | None = None,
    source: str | None = None,
) -> str:
    """Render effective publication, verified contributions, gaps and exceptions."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise TypeError(f"Invalid discovery manifest: {manifest_path}")
    lineage = manifest.get("lineage")
    if not isinstance(lineage, dict):
        raise TypeError(f"Discovery manifest is missing lineage: {manifest_path}")
    domain_dir = Path(str(lineage.get("domain_dir") or manifest_path.parent.parent))
    index_path = domain_dir / "download_index.csv"
    run_id = str(manifest.get("run_id") or "")
    published = _read_published(index_path)
    current_contract = (
        manifest.get("stage_summaries", {}).get("operator_view", {})
        if isinstance(manifest.get("stage_summaries"), dict)
        else {}
    )
    if not isinstance(current_contract, dict):
        current_contract = {}

    owned_records = {
        _record_key(record, run_id): record
        for record in manifest.get("downloads", [])
        if isinstance(record, dict)
    }
    effective: list[dict[str, Any]] = []
    contracts: dict[str, dict[str, Any]] = {}
    for row in published:
        record = {**row, **owned_records.get(_record_key(row, run_id), {})}
        owner_run = str(record.get("run_id") or "")
        if owner_run not in contracts:
            contracts[owner_run] = _run_contract(domain_dir, owner_run, manifest)
        record["_coverage_contract_matches"] = _contract_matches(
            contracts[owner_run], current_contract
        )
        if _matches(record, target=target, field=field, source=source):
            effective.append(record)

    records = [
        (position, record)
        for position, record in enumerate(manifest.get("downloads", []))
        if isinstance(record, dict) and _matches(record, target=target, field=None, source=source)
    ]
    overrides = [
        (position, record)
        for position, record in records
        if record.get("human_decision") in {"keep", "reject"}
    ]
    exceptions = [
        (position, record)
        for position, record in records
        if record.get("human_decision") not in {"keep", "reject"}
        and (
            record.get("status") != "downloaded"
            or record.get("review_failed")
            or record.get("eligibility_state") in {"held", "unreadable"}
            or record.get("retryable")
            or record.get("review_unverifiable")
        )
    ]
    routine_mirrors = sum(bool(record.get("review_redundant")) for _, record in records)
    manifest_errors = manifest.get("errors") or []
    if not isinstance(manifest_errors, list):
        raise TypeError("Discovery manifest errors must be a list")
    if any(not isinstance(error, dict) for error in manifest_errors):
        raise TypeError("Discovery manifest error records must be objects")
    visible_errors = [
        error
        for error in manifest_errors
        if (
            not target
            or target.casefold()
            in str(error.get("target_label") or error.get("target_id") or "").casefold()
        )
        and (
            not source
            or source.casefold()
            in " ".join(
                str(error.get(key) or "") for key in ("document_path", "url", "message", "error")
            ).casefold()
        )
    ]

    lines = [
        "Read-only operator view — effective published sources",
        f"Run: {run_id or manifest_path.parent.name}",
        f"Effective published source records: {len(effective)}",
    ]
    review_path = Path(str(lineage.get("review_index_csv") or manifest_path.parent / "review.csv"))
    ledger_rows: set[str] = set()
    if review_path.is_file():
        with review_path.open(encoding="utf-8", newline="") as handle:
            editable_rows = 0
            for row in csv.DictReader(handle):
                editable_rows += 1
                ledger_rows.add(str(row.get("relative_path") or ""))
        lines.append(f"Editable audit ledger: {review_path} ({editable_rows} rows; unchanged)")
    else:
        lines.append(f"Editable audit ledger unavailable: {review_path}")
    if current_contract.get("coverage_fields"):
        fields = [str(value) for value in current_contract["coverage_fields"]]
        goal = current_contract.get("coverage_goal")
        lines.append(
            "Coverage contract: "
            + ", ".join(fields)
            + (f"; stop goal {goal:g}" if isinstance(goal, (int, float)) else "; no stop goal")
        )
    else:
        fields = []
        goal = None
        lines.append("Coverage contract: not stored for this run; no percentage inferred")

    lines.append("Published sources (informational; selection is not a human decision):")
    if not effective and not exceptions and not overrides and not visible_errors:
        lines.append("No matching published source or exception records.")
    for record in effective[:_DEFAULT_SOURCE_LIMIT]:
        label = _label(record)
        location = str(record.get("relative_path") or record.get("path") or "path unavailable")
        owner_run = str(record.get("run_id") or "unknown run")
        supports = _field_support(record)
        if supports:
            for field_id, quote in supports.items():
                qualified = bool(record.get("_coverage_contract_matches"))
                contract_note = (
                    "" if qualified else " [contract unknown/mismatched; not gap credit]"
                )
                locator = _field_locator(record, field_id)
                locator_note = f" ({locator})" if locator else ""
                lines.append(
                    f"- {label} · {field_id}: “{quote}”{locator_note} — "
                    f"{record.get('url') or record.get('source_url') or 'URL unavailable'} "
                    f"[{location}; run {owner_run}]{contract_note}"
                )
        else:
            decision = str(record.get("human_decision") or "")
            note = f"manual {decision}; " if decision else ""
            if record.get("source") == "configured":
                note += "configured source; "
            lines.append(
                f"- {label} · no earned field evidence ({note}informational only) — "
                f"{record.get('url') or record.get('source_url') or 'URL unavailable'} "
                f"[{location}; run {owner_run}]"
            )
    if len(effective) > _DEFAULT_SOURCE_LIMIT:
        lines.append(
            f"- {len(effective) - _DEFAULT_SOURCE_LIMIT} more published source record(s); "
            f"drill down with --view-target, --view-field or --view-source."
        )

    metrics = (
        manifest.get("stage_summaries", {})
        .get("acceptance_metrics", {})
        .get("unknown_target_discovery", {})
        .get("targets", [])
    )
    if not isinstance(metrics, list):
        metrics = []
    if fields:
        coverage_by_target: dict[str, set[str]] = defaultdict(set)
        label_by_target: dict[str, str] = {}
        for record in effective:
            if not record.get("_coverage_contract_matches"):
                continue
            target_id = str(record.get("target_id") or "_shared")
            label_by_target[target_id] = _label(record)
            coverage_by_target[target_id].update(_field_support(record))
        for metric in metrics:
            if isinstance(metric, dict) and metric.get("target_id"):
                key = str(metric["target_id"])
                label_by_target.setdefault(key, str(metric.get("target_label") or key))
                coverage_by_target.setdefault(key, set())
        lines.append("Target coverage (effective sources with matching stored contract only):")
        for target_id, label in sorted(
            label_by_target.items(), key=lambda item: item[1].casefold()
        ):
            covered = coverage_by_target.get(target_id, set()) & set(fields)
            missing = sorted(set(fields) - covered)
            result = f"{len(covered)}/{len(fields)}"
            if goal is not None:
                ratio = Fraction(str(goal))
                met = len(covered) * ratio.denominator >= ratio.numerator * len(fields)
                result += " — goal met" if met else " — short"
            lines.append(
                f"- {label}: {result}; missing {', '.join(missing) if missing else 'none'}"
            )
    pending_metrics = [
        metric
        for metric in metrics
        if isinstance(metric, dict) and metric.get("source_status") == "pending"
    ]
    if pending_metrics:
        lines.append("Target-only acquisition exceptions:")
        for metric in pending_metrics:
            reason = ", ".join(metric.get("pending_reasons") or []) or "acquisition unfinished"
            label = (
                metric.get("target_label")
                or metric.get("target_id")
                or f"target index {metric.get('target_index')}"
            )
            lines.append(f"- {label}: {reason}")

    lines.append(f"Outstanding exceptions: {len(exceptions)}")
    lines.extend(
        _audit_line(position, record, run_id, ledger_rows) for position, record in exceptions
    )
    lines.append(f"Manual overrides: {len(overrides)}")
    lines.extend(
        _audit_line(position, record, run_id, ledger_rows) for position, record in overrides
    )
    if visible_errors:
        lines.append("Manifest errors (including errors without an editable row):")
        lines.extend(
            [
                f"- {error.get('stage') or 'unknown stage'} · "
                f"{error.get('target_label') or error.get('target_id') or 'target unavailable'} · "
                f"{error.get('document_path') or error.get('url') or 'path unavailable'} · "
                f"{error.get('message') or error.get('error') or 'error details unavailable'}"
                for error in visible_errors
            ]
        )
    if routine_mirrors:
        lines.append(f"Routine source mirrors grouped: {routine_mirrors}")
    lines.append(f"Full audit: {manifest_path} and {index_path}")
    return "\n".join(lines)
