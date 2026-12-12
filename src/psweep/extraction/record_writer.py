"""Canonical extraction-record writer for the shared workflow."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, UTC
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from psweep.exceptions import SchemaValidationError
from psweep.utils.error_taxonomy import normalize_error_records
from psweep.utils.file_io import atomic_write
from psweep.utils.item_matcher import get_nested_value
from psweep.utils.page_range import (
    PageRanges,
    format_page_ranges,
    page_numbers,
    ranges_from_pages,
)
from psweep.extraction.schema_utils import (
    record_validator as load_record_validator,
    validate_payload,
)

if TYPE_CHECKING:
    from psweep.extraction.provenance import SourceContext
    from psweep.utils.schema_metadata import SchemaMetadata

CONTRACT_VERSION = "3.0.0"


def _resolve_lineage_artifact_id(
    *,
    runtime_artifact: dict[str, Any] | None,
    run_id: str | None,
    default_fragment: str,
) -> str:
    artifact_id = (runtime_artifact or {}).get("artifact_id")
    if isinstance(artifact_id, str) and artifact_id.strip():
        return artifact_id
    lineage_artifact = ((runtime_artifact or {}).get("lineage") or {}).get("artifact_id")
    if isinstance(lineage_artifact, str) and lineage_artifact.strip():
        return lineage_artifact
    run_fragment = (run_id or default_fragment).replace("run://", "")
    return f"artifact://runtime/{run_fragment}"


def build_lineage(
    *,
    runtime_artifact: dict[str, Any] | None,
    run_id: str | None,
    model: str,
    provider: str | None,
    schema_id: str | None,
    default_run_fragment: str,
    extracted_at: str,
) -> dict[str, Any]:
    """Build canonical lineage metadata for extraction records."""
    return {
        "artifact_id": _resolve_lineage_artifact_id(
            runtime_artifact=runtime_artifact,
            run_id=run_id,
            default_fragment=default_run_fragment,
        ),
        "run_id": run_id or f"run://{default_run_fragment}",
        "model": model,
        "provider": provider or "unknown",
        "schema_id": schema_id,
        "extracted_at": extracted_at,
    }


def _pages(numbers: list[int]) -> str:
    return format_page_ranges(ranges_from_pages(numbers))


def record_extraction_scope(
    result: Any,
    *,
    page_ranges: PageRanges | None = None,
    omitted_page_ranges: PageRanges | None = None,
    section_filtered: bool = False,
    parser_scope: dict | None = None,
    targeting_incomplete: bool = False,
    visual_pages: list[int] | None = None,
    auto_targeted: bool = False,
) -> None:
    """Retain selected-input limitations in the canonical result.

    ``auto_targeted`` marks ``page_ranges`` chosen by automatic page targeting.
    Once another selected page was read, a selected page no parser could read is
    then reported like a page the cap left out (or as image-only when its image
    was sent), not as partial parser coverage.
    """
    coverage = dict(getattr(result, "coverage", None) or {})
    warnings = list(getattr(result, "validation_notes", None) or [])
    scope = parser_scope or {}
    extracted = scope.get("extracted_pages", [])
    unreadable = [e["page"] for e in scope.get("pages") or () if e["status"] == "unreadable"]
    tolerated = unreadable if auto_targeted and page_ranges is not None and extracted else []
    left_out = [page for page in tolerated if page not in (visual_pages or ())]
    if page_ranges is not None:
        coverage["selected_page_ranges"] = [list(rng) for rng in page_ranges]
        warnings.append(
            f"Extraction limited to selected pages {format_page_ranges(page_ranges)}; "
            "not a full-document coverage guarantee."
        )
    if omitted_page_ranges or left_out:
        omitted = ranges_from_pages([*page_numbers(omitted_page_ranges or ()), *left_out])
        coverage["omitted_page_ranges"] = [list(rng) for rng in omitted]
    if omitted_page_ranges:
        warnings.append(
            "Page targeting left out relevant pages "
            f"{format_page_ranges(omitted_page_ranges)} to stay within max_selected_pages."
        )
    if left_out:
        warnings.append(
            f"Page targeting left out unreadable pages {_pages(left_out)}: "
            "they could not be read as text or OCR."
        )
    if targeting_incomplete:
        coverage["targeting_incomplete"] = True
        warnings.append(
            "Page targeting could not confirm every cross-reference; the selection is a "
            "known partial and may omit needed pages."
        )
    if section_filtered:
        coverage["section_filtered"] = True
        warnings.append(
            "Extraction limited to selected sections; not a full-document coverage guarantee."
        )
    if scope.get("page_count") is not None:
        coverage["page_count"] = scope["page_count"]
        coverage["extracted_pages"] = extracted
        coverage["parser_partial"] = set(scope["selected_pages"]) - set(tolerated) != set(extracted)
        if unreadable:
            coverage["unreadable_pages"] = unreadable
        if coverage["parser_partial"]:
            warnings.append(
                f"PDF pages {_pages(unreadable)} could not be read as text or OCR; "
                "not all requested source pages were extracted."
                if unreadable and not tolerated
                else "PDF parser coverage is partial: missing selected pages; "
                "not all requested source pages were extracted."
            )
        image_only = [page for page in visual_pages or () if page in unreadable]
        if image_only:
            coverage["image_only_pages"] = image_only
            warnings.append(
                f"Values from PDF pages {_pages(image_only)} rest on page images only; "
                "their quotes cannot be checked against source text."
            )
    result.coverage = coverage
    result.validation_notes = warnings


def build_extraction_record(
    *,
    doc_path: Path,
    source_document_id: str,
    source: SourceContext | None = None,
    result: Any,
    model: str,
    provider: str | None,
    runtime_artifact: dict[str, Any] | None = None,
    run_id: str | None = None,
    schema_id: str | None = None,
    schema_metadata: SchemaMetadata,
    source_sha256: str,
    input_provenance: dict[str, Any],
    input_fingerprint: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Build a source-identified record using domain schema metadata.

    ``source_sha256`` is the digest of the captured source version the payload
    was extracted from; the live path is never rehashed to certify it.
    ``input_provenance`` records how that source was read (mode, per-page
    representation, image use).
    """
    item_array_key = schema_metadata.get_main_data_array()
    items = get_nested_value(result.data, item_array_key)
    if not isinstance(items, list):
        message = f"Schema-declared main data array '{item_array_key}' must be an array."
        raise SchemaValidationError(message)
    num_items = len(items)
    if input_fingerprint is not None and (
        not isinstance(input_fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", input_fingerprint)
    ):
        message = "Extraction input_fingerprint must be a lowercase SHA-256 digest."
        raise ValueError(message)
    source_identity = hashlib.sha256(
        doc_path.resolve().as_posix().encode("utf-8"),
    ).hexdigest()
    extracted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    lineage = build_lineage(
        runtime_artifact=runtime_artifact,
        run_id=run_id,
        model=model,
        provider=provider,
        schema_id=schema_id,
        default_run_fragment=uuid4().hex,
        extracted_at=extracted_at,
    )
    if input_fingerprint is not None:
        lineage["input_fingerprint"] = input_fingerprint

    run_fragment = lineage["run_id"].replace("run://", "")
    record = {
        "record_id": f"record://{run_fragment}/{source_identity}",
        "item_count": num_items,
        "contract_version": CONTRACT_VERSION,
        "document": {
            "source_document_id": source_document_id,
            "source_path": doc_path.as_posix(),
            "source_filename": doc_path.name,
            "source_sha256": source_sha256,
            "source_url": source.url if source else None,
            "source_scope": source.scope if source else None,
            "target_id": source.target_id if source else None,
            **(
                {"review_evidence": source.review_evidence}
                if source and source.review_evidence
                else {}
            ),
        },
        "lineage": lineage,
        "input": input_provenance,
        "payload": result.data,
        "quality": {
            "status": getattr(result, "status", "extracted"),
            "completeness": getattr(result, "completeness_score", None),
            "unverified_quotes": getattr(result, "unverified_quotes", 0),
            "off_candidate_items": getattr(result, "off_candidate_items", 0),
            "warnings": list(getattr(result, "validation_notes", []) or []),
            "errors": normalize_error_records(
                getattr(result, "processing_errors", None) or getattr(result, "errors", None)
            ),
        },
        "processing_metrics": {
            "duration_seconds": getattr(result, "processing_time", 0.0),
            "cost_usd": getattr(result, "cost", 0.0),
            "input_tokens": getattr(result, "input_tokens", None),
            "output_tokens": getattr(result, "output_tokens", None),
        },
    }
    coverage = getattr(result, "coverage", None)
    if coverage:
        record["processing_metrics"]["coverage"] = coverage
    return record, num_items


def write_extraction_record(
    output_path: Path,
    *,
    doc_path: Path,
    source_document_id: str,
    source: SourceContext | None = None,
    result: Any,
    model: str,
    provider: str | None,
    runtime_artifact: dict[str, Any] | None = None,
    run_id: str | None = None,
    schema_id: str | None = None,
    schema_metadata: SchemaMetadata,
    source_sha256: str,
    input_provenance: dict[str, Any],
    input_fingerprint: str | None = None,
    payload_validator: Any,
    record_validator: Any = None,
) -> tuple[int, str]:
    """Publish atomically and return item count and exact published-byte SHA-256.

    ``payload_validator`` is the resolved domain-schema validator. It is the
    final acceptance gate: the payload is checked after every mutation
    (normalization, roster filtering, quote verification) and before the
    envelope check and publication, so a contract-invalid payload never
    replaces an existing record.
    """
    validate_payload(result.data, payload_validator)
    record, num_items = build_extraction_record(
        doc_path=doc_path,
        source_document_id=source_document_id,
        source=source,
        result=result,
        model=model,
        provider=provider,
        runtime_artifact=runtime_artifact,
        run_id=run_id,
        schema_id=schema_id,
        schema_metadata=schema_metadata,
        source_sha256=source_sha256,
        input_provenance=input_provenance,
        input_fingerprint=input_fingerprint,
    )
    if record_validator is None:
        record_validator = load_record_validator()
    record_validator.validate(record)
    content = json.dumps(record, indent=2, sort_keys=True, allow_nan=False).encode("utf-8")
    atomic_write(output_path, content)
    return num_items, hashlib.sha256(content).hexdigest()
