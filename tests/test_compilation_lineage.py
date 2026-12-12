"""Tests for run_id lineage propagation into compiled outputs."""

import json
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

from psweep.compilation.data_compiler import DataCompiler
from psweep.compilation.deduplicator import Deduplicator
from psweep.utils.schema_metadata import SchemaMetadata


from _helpers import write_json as _write_json


def _write_schema(path: Path) -> None:
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$metadata": {
            "domain": "Test",
            "version": "1.0.0",
            "extraction": {
                "main_data_array": "items",
                "context_objects": ["metadata"],
                "document_type": "Test Document",
            },
            "identity": {
                "deduplication": {
                    "key_fields": ["name"],
                    "ignore_fields": ["notes"],
                }
            },
        },
        "type": "object",
        "properties": {
            "metadata": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "jurisdiction": {"type": "string"},
                    "state": {"type": "string"},
                },
            },
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "title": "Charge Name"},
                        "value": {"type": "number"},
                    },
                },
            },
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(schema, indent=2), encoding="utf-8")


def test_compilation_includes_run_id_from_extraction_record_payload(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)

    extracted_dir = tmp_path / "processed/tariffs"
    _write_json(
        extracted_dir / "doc1.json",
        {
            "record_id": "record-1",
            "contract_version": "1.0.0",
            "document": {
                "source_document_id": "doc-1",
                "source_path": "documents/tariffs/doc1.pdf",
                "source_filename": "doc1.pdf",
            },
            "lineage": {
                "run_id": "run://deterministic1111",
                "artifact_id": "artifact://runtime/abc123",
                "model": "gpt-5",
                "provider": "azure",
                "extracted_at": "2026-03-24T00:00:00Z",
            },
            "payload": {
                "metadata": {"id": "T-1", "jurisdiction": "Example City"},
                "items": [{"name": "Charge A", "value": 10}],
            },
        },
    )

    schema_metadata = SchemaMetadata(schema_path)
    compiler = DataCompiler(schema_metadata=schema_metadata, verbose=False, debug=False)
    df, _ = compiler.compile_from_directory(extracted_dir)

    assert not df.empty
    assert "Run Id" in df.columns
    assert "Artifact Id" in df.columns
    assert df.iloc[0]["Run Id"] == "run://deterministic1111"
    assert df.iloc[0]["Artifact Id"] == "artifact://runtime/abc123"


def test_rows_carry_source_url_and_document_and_can_partition_by_document(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)
    extracted_dir = tmp_path / "processed/tariffs"
    for name, url in (("found", "https://utility.example/tariff.pdf"), ("manual", None)):
        _write_json(
            extracted_dir / f"{name}.json",
            {
                "document": {
                    "source_document_id": f"utility/{name}.pdf",
                    "source_path": f"documents/{name}.pdf",
                    "source_url": url,
                },
                "payload": {
                    "metadata": {"id": name, "jurisdiction": "Example City"},
                    "items": [{"name": "Customer Charge", "value": 10}],
                },
            },
        )

    def compile_rows(**dedup):
        metadata = SchemaMetadata(
            schema_path,
            metadata_overrides={
                "identity": {"deduplication": dedup},
                "compilation": {"output": {"column_order": ["Source Document", "Source URL"]}},
            },
        )
        compiler = DataCompiler(schema_metadata=metadata, verbose=False, debug=False)
        df, _ = compiler.compile_from_directory(extracted_dir)
        return compiler._prepare_output_dataframe(df)

    assert len(compile_rows()) == 1
    out = compile_rows(partition_fields=["Source Document"])
    assert list(out.columns[:2]) == ["Source Document", "Source URL"]
    rows = out.set_index("id")
    assert rows.loc["found", "Source Document"] == "utility/found.pdf"
    assert rows.loc["found", "Source URL"] == "https://utility.example/tariff.pdf"
    assert rows.loc["manual", "Source Document"] == "utility/manual.pdf"
    assert pd.isna(rows.loc["manual", "Source URL"])

    preview = Deduplicator(schema_metadata=SchemaMetadata(schema_path)).preview_deduplication(
        pd.DataFrame(
            {"Name": "Charge A", "Value": 10, "Source URL": url, "Source Document": url}
            for url in ("https://a.example/1.pdf", "https://b.example/2.pdf")
        )
    )
    assert preview["duplicates_removed"] == 1
    assert preview["suspicious_groups_count"] == 0


def test_compilation_includes_run_id_from_validation_extraction_record(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)

    extracted_dir = tmp_path / "processed/validation/test_doc"
    _write_json(
        extracted_dir / "gpt-4o.json",
        {
            "record_id": "record-validation-1",
            "contract_version": "1.0.0",
            "document": {
                "source_document_id": "T-2",
                "source_path": "documents/validation/test_doc.pdf",
                "source_filename": "test_doc.pdf",
            },
            "lineage": {
                "run_id": "run://deterministic2222",
                "artifact_id": "artifact://runtime/def456",
                "model": "gpt-4o",
                "provider": "openai",
                "extracted_at": "2026-03-24T00:00:00Z",
            },
            "payload": {
                "metadata": {"id": "T-2", "jurisdiction": "Example County"},
                "items": [{"name": "Charge B", "value": 20}],
            },
        },
    )

    schema_metadata = SchemaMetadata(schema_path)
    compiler = DataCompiler(schema_metadata=schema_metadata, verbose=False, debug=False)
    df, _ = compiler.compile_from_directory(extracted_dir)

    assert not df.empty
    assert "Run Id" in df.columns
    assert "Artifact Id" in df.columns
    assert df.iloc[0]["Run Id"] == "run://deterministic2222"
    assert df.iloc[0]["Artifact Id"] == "artifact://runtime/def456"


def test_compilation_supports_extraction_record_payload_lineage(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)

    extracted_dir = tmp_path / "processed/contracts"
    _write_json(
        extracted_dir / "record-1.json",
        {
            "record_id": "record-1",
            "contract_version": "1.0.0",
            "document": {
                "source_document_id": "doc-1",
                "source_path": "documents/contracts/doc-1.pdf",
                "source_filename": "doc-1.pdf",
            },
            "lineage": {
                "artifact_id": "artifact://runtime/ghi789",
                "run_id": "run://deterministic3333",
                "model": "gpt-5",
                "provider": "azure",
                "extracted_at": "2026-03-24T00:00:00Z",
            },
            "quality": {
                "warnings": [],
                "errors": [
                    {
                        "stage": "extract",
                        "category": "document_processing",
                        "code": "document_extraction_failed",
                        "message": "OCR text quality degraded",
                        "retryable": False,
                        "source": {
                            "document_path": "documents/contracts/doc-1.pdf",
                            "model": "gpt-5",
                            "provider": "azure",
                        },
                    }
                ],
            },
            "payload": {
                "metadata": {"id": "T-3", "jurisdiction": "Example Borough"},
                "items": [{"name": "Charge C", "value": 30}],
            },
        },
    )

    schema_metadata = SchemaMetadata(schema_path)
    compiler = DataCompiler(schema_metadata=schema_metadata, verbose=False, debug=False)
    df, _ = compiler.compile_from_directory(extracted_dir)

    assert not df.empty
    assert "Run Id" in df.columns
    assert "Artifact Id" in df.columns
    assert "Run_Id" not in df.columns
    assert "Artifact_Id" not in df.columns
    assert df.iloc[0]["Run Id"] == "run://deterministic3333"
    assert df.iloc[0]["Artifact Id"] == "artifact://runtime/ghi789"
    assert df.iloc[0]["Error Count"] == 1
    assert df.iloc[0]["Error Categories"] == "document_processing"
    assert "OCR text quality degraded" in df.iloc[0]["Error Messages"]
    assert df.iloc[0]["jurisdiction"] == "Example Borough"


def test_compilation_skips_non_record_metadata_files(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)

    extracted_dir = tmp_path / "processed/validation/test_doc"
    _write_json(
        extracted_dir / "metadata.json",
        {
            "document": "test_doc",
            "models": ["gpt-4o", "gpt-4.1"],
            "status": "completed",
        },
    )
    _write_json(
        extracted_dir / "gpt-4o.json",
        {
            "record_id": "record-validation-2",
            "contract_version": "1.0.0",
            "document": {
                "source_document_id": "T-4",
                "source_path": "documents/validation/test_doc.pdf",
                "source_filename": "test_doc.pdf",
            },
            "lineage": {
                "artifact_id": "artifact://runtime/jkl012",
                "run_id": "run://deterministic4444",
                "model": "gpt-4o",
                "provider": "openai",
                "extracted_at": "2026-03-24T00:00:00Z",
            },
            "payload": {
                "metadata": {"id": "T-4", "jurisdiction": "Example Parish"},
                "items": [{"name": "Charge D", "value": 40}],
            },
        },
    )

    schema_metadata = SchemaMetadata(schema_path)
    compiler = DataCompiler(schema_metadata=schema_metadata, verbose=False, debug=False)
    df, _ = compiler.compile_from_directory(extracted_dir)

    assert len(df) == 1
    assert df.iloc[0]["Run Id"] == "run://deterministic4444"
    assert df.iloc[0]["Artifact Id"] == "artifact://runtime/jkl012"
    assert df.iloc[0]["jurisdiction"] == "Example Parish"


def test_compilation_exclude_fields_can_come_from_runtime_overrides(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)

    extracted_dir = tmp_path / "processed/contracts"
    _write_json(
        extracted_dir / "record-2.json",
        {
            "record_id": "record-2",
            "contract_version": "1.0.0",
            "document": {
                "source_document_id": "doc-2",
                "source_path": "documents/contracts/doc-2.pdf",
                "source_filename": "doc-2.pdf",
            },
            "lineage": {
                "artifact_id": "artifact://runtime/mno345",
                "run_id": "run://deterministic5555",
                "model": "gpt-5",
                "provider": "azure",
                "extracted_at": "2026-03-24T00:00:00Z",
            },
            "payload": {
                "metadata": {
                    "id": "T-5",
                    "jurisdiction": "Example District",
                    "internal_note": "drop me",
                },
                "items": [{"name": "Charge E", "value": 50}],
            },
        },
    )

    schema_metadata = SchemaMetadata(
        schema_path,
        metadata_overrides={
            "compilation": {
                "output": {
                    "exclude_fields": ["internal_note"],
                }
            }
        },
    )
    compiler = DataCompiler(schema_metadata=schema_metadata, verbose=False, debug=False)
    df, _ = compiler.compile_from_directory(extracted_dir)

    assert not df.empty
    assert "internal_note" not in compiler._prepare_output_dataframe(df).columns
    assert df.iloc[0]["jurisdiction"] == "Example District"


def test_compilation_output_overrides_apply_to_saved_exports(tmp_path) -> None:
    """Runtime output overrides should shape saved CSV and Excel exports."""
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)

    schema_metadata = SchemaMetadata(
        schema_path,
        metadata_overrides={
            "compilation": {
                "output": {
                    "column_order": [
                        "jurisdiction",
                        "Run Id",
                        "Charge Name",
                        "value",
                    ],
                    "freeze_columns": 3,
                    "auto_width": False,
                }
            }
        },
    )
    compiler = DataCompiler(
        schema_metadata=schema_metadata,
        verbose=False,
        debug=False,
    )

    export_frame = pd.DataFrame(
        [
            {
                "jurisdiction": "Example District",
                "Run Id": "run://deterministic6666",
                "name": "Charge F",
                "value": 60,
                "Artifact Id": "artifact://runtime/pqr678",
            }
        ]
    )

    csv_path = tmp_path / "output.csv"
    excel_path = tmp_path / "output.xlsx"
    compiler.save_csv(export_frame, csv_path)
    compiler.save_excel(export_frame, excel_path)

    csv_headers = csv_path.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert csv_headers == [
        "jurisdiction",
        "Run Id",
        "Charge Name",
        "value",
        "id",
        "state",
        "Artifact Id",
    ]

    workbook = load_workbook(excel_path)
    worksheet = workbook["Data"]
    excel_headers = [cell.value for cell in worksheet[1]]
    assert excel_headers == [
        "jurisdiction",
        "Run Id",
        "Charge Name",
        "value",
        "id",
        "state",
        "Artifact Id",
    ]
    assert worksheet.freeze_panes == "D2"


def test_preview_deduplication_flags_conflicting_non_key_values_as_suspicious(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)

    schema_metadata = SchemaMetadata(schema_path)
    deduplicator = Deduplicator(schema_metadata=schema_metadata)
    df = pd.DataFrame(
        [
            {
                "Jurisdiction": "Example Borough",
                "Name": "Charge A",
                "Value": 10,
                "Run Id": "run://1",
                "Notes": "first copy",
            },
            {
                "Jurisdiction": "Example Borough",
                "Name": "Charge A",
                "Value": 12,
                "Run Id": "run://2",
                "Notes": "second copy",
            },
        ]
    )

    preview = deduplicator.preview_deduplication(df)

    assert preview["duplicates_removed"] == 1
    assert preview["suspicious_groups_count"] == 1
    assert preview["suspicious_groups_by_severity"] == {"high": 1, "medium": 0, "low": 0}
    assert len(preview["warnings"]) == 1
    assert preview["duplicate_groups"][0]["suspicious"] is True
    assert preview["duplicate_groups"][0]["severity"] == "high"
    assert preview["duplicate_groups"][0]["conflicting_columns"] == ["Value"]
    assert preview["suspicious_groups"][0]["severity"] == "high"
    assert preview["suspicious_groups"][0]["conflicting_columns"] == ["Value"]


def test_preview_deduplication_uses_schema_numeric_fields_for_high_severity(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_json(
        schema_path,
        {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "$metadata": {
                "domain": "Test",
                "version": "1.0.0",
                "extraction": {
                    "main_data_array": "items",
                    "context_objects": ["metadata"],
                    "document_type": "Test Document",
                },
                "identity": {
                    "deduplication": {
                        "key_fields": ["name"],
                        "ignore_fields": ["notes"],
                    }
                },
            },
            "type": "object",
            "properties": {
                "metadata": {"type": "object"},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "distance_measure": {"type": "number"},
                        },
                    },
                },
            },
        },
    )

    schema_metadata = SchemaMetadata(schema_path)
    deduplicator = Deduplicator(schema_metadata=schema_metadata)
    df = pd.DataFrame(
        [
            {
                "Jurisdiction": "Example Borough",
                "Name": "Charge A",
                "Distance Measure": 10,
                "Run Id": "run://1",
                "Notes": "first copy",
            },
            {
                "Jurisdiction": "Example Borough",
                "Name": "Charge A",
                "Distance Measure": 12,
                "Run Id": "run://2",
                "Notes": "second copy",
            },
        ]
    )

    preview = deduplicator.preview_deduplication(df)

    assert preview["duplicates_removed"] == 1
    assert preview["duplicate_groups"][0]["conflicting_columns"] == ["Distance Measure"]
    assert preview["duplicate_groups"][0]["severity"] == "high"
    assert preview["suspicious_groups_by_severity"] == {"high": 1, "medium": 0, "low": 0}


def _write_record_with_state(path: Path, state: str) -> None:
    _write_json(
        path,
        {
            "record_id": "r1",
            "contract_version": "1.0.0",
            "document": {
                "source_document_id": "d1",
                "source_path": "documents/x/d1.pdf",
                "source_filename": "d1.pdf",
            },
            "lineage": {
                "run_id": "run://s",
                "artifact_id": "artifact://s",
                "model": "gpt-5",
                "provider": "azure",
                "extracted_at": "2026-03-24T00:00:00Z",
            },
            "payload": {
                "metadata": {"id": "T-1", "state": state},
                "items": [{"name": "Charge A", "value": 10}],
            },
        },
    )


def test_state_normalization_is_opt_in(tmp_path) -> None:
    """Without normalization.state_column, raw state values are preserved."""
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)
    extracted_dir = tmp_path / "processed/tariffs"
    _write_record_with_state(extracted_dir / "doc1.json", "Utah")

    compiler = DataCompiler(schema_metadata=SchemaMetadata(schema_path), verbose=False, debug=False)
    df, _ = compiler.compile_from_directory(extracted_dir)
    assert df.iloc[0]["state"] == "Utah"


def test_state_normalization_abbreviates_configured_field(tmp_path) -> None:
    schema_path = tmp_path / "schema.json"
    _write_schema(schema_path)
    extracted_dir = tmp_path / "processed/tariffs"
    _write_record_with_state(extracted_dir / "doc1.json", "Utah")

    schema_metadata = SchemaMetadata(
        schema_path,
        metadata_overrides={"compilation": {"normalization": {"state_column": "state"}}},
    )
    compiler = DataCompiler(schema_metadata=schema_metadata, verbose=False, debug=False)
    df, _ = compiler.compile_from_directory(extracted_dir)
    assert df.iloc[0]["state"] == "UT"


def test_preview_deduplication_keeps_distinct_numeric_keys_with_missing_values(
    tmp_path,
) -> None:
    schema_path = tmp_path / "schema.json"
    _write_json(
        schema_path,
        {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "$metadata": {
                "domain": "Test",
                "version": "1.0.0",
                "extraction": {
                    "main_data_array": "items",
                    "context_objects": ["metadata"],
                },
                "identity": {
                    "deduplication": {
                        "key_fields": ["distance_measure"],
                        "ignore_fields": [],
                    }
                },
            },
            "type": "object",
            "properties": {
                "metadata": {"type": "object"},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "distance_measure": {"type": "number"},
                        },
                    },
                },
            },
        },
    )
    deduplicator = Deduplicator(schema_metadata=SchemaMetadata(schema_path))

    df = pd.DataFrame(
        [
            {"Distance Measure": 50, "Run Id": "run://1"},
            {"Distance Measure": 100, "Run Id": "run://2"},
            {"Distance Measure": "", "Run Id": "run://3"},
        ]
    )

    preview = deduplicator.preview_deduplication(df)
    assert preview["duplicates_removed"] == 0
    assert preview["suspicious_groups_count"] == 0
