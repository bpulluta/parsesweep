"""Discovery failures remain visible to CLI and pipeline automation."""

import csv
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from psweep.cli.commands_discover import discover
from psweep.cli import operator_view
from psweep.discovery import DiscoveryEngine, DiscoveryRequest
from discovery_helpers import FakeResponse, make_candidate


@pytest.mark.parametrize("flags", [[], ["-q"], ["-v"]])
@pytest.mark.parametrize(
    "status,errors,expected",
    [
        ("success", [], 0),
        ("failed", [{"stage": "discovery.download", "message": "HTTP403"}], 1),
        (
            "partial_failure",
            [{"stage": "discovery.download", "message": "HTTP403"}],
            3,
        ),
        ("success", [{"stage": "discovery.download", "message": "HTTP403"}], 1),
        ("empty", [], 2),
    ],
)
def test_cli_exit_matches_manifest_at_every_verbosity(
    monkeypatch,
    tmp_path,
    flags,
    status,
    errors,
    expected,
):
    """Quiet output cannot bypass recorded failure or empty results."""
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"status": status, "errors": errors, "notes": []}))
    monkeypatch.setattr(
        DiscoveryEngine,
        "run",
        lambda _self, _request: SimpleNamespace(
            manifest_path=manifest,
            documents_dir=tmp_path / "documents",
            run_id="fixture",
            curated_dir=None,
            curated_count=0,
            review_index_path=None,
        ),
    )
    result = CliRunner().invoke(discover, ["--domain", "fixture", "--query", "fixture", *flags])
    assert result.exit_code == expected, result.output
    if "-q" in flags:
        assert str(manifest) in result.output
    if expected:
        assert "Discovery complete" not in result.output


@pytest.mark.parametrize("body", ["not json", "[]", "{}"])
def test_bad_manifest_fails_closed(monkeypatch, tmp_path, body):
    """A missing result contract is not an empty successful manifest."""
    manifest = tmp_path / "manifest.json"
    manifest.write_text(body)
    monkeypatch.setattr(
        DiscoveryEngine,
        "run",
        lambda _self, _request: SimpleNamespace(
            manifest_path=manifest,
            run_id="fixture",
            documents_dir=tmp_path,
        ),
    )
    result = CliRunner().invoke(discover, ["--domain", "fixture", "--query", "fixture", "-q"])
    assert result.exit_code == 1
    assert "manifest" in result.output.lower()


def test_discover_prints_read_only_operator_view_after_publication(monkeypatch, tmp_path):
    run = tmp_path / "discovered/runs/run-1"
    run.mkdir(parents=True)
    documents = run / "documents"
    documents.mkdir()
    curated = run / "curated"
    curated.mkdir()
    review = run / "review.csv"
    review.write_text(
        "relative_path,human_decision\nreport.pdf,\n",
        encoding="utf-8",
    )
    index = tmp_path / "discovered/download_index.csv"
    index.parent.mkdir(exist_ok=True)
    with index.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "run_id",
                "target_id",
                "target_label",
                "relative_path",
                "url",
                "review_is_primary",
                "review_evidence",
                "curated_selected",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "run_id": "run-1",
                "target_id": "target-1",
                "target_label": "Example target",
                "relative_path": "report.pdf",
                "url": "https://source.test/report",
                "review_is_primary": "True",
                "review_evidence": json.dumps(
                    {
                        "coverage": {
                            "status": {
                                "quote": "Currently active.",
                                "page": 2,
                            }
                        }
                    }
                ),
                "curated_selected": "True",
            }
        )
    manifest = run / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "status": "success",
                "errors": [],
                "notes": [],
                "downloads": [],
                "lineage": {
                    "domain_dir": str(index.parent),
                    "review_index_csv": str(review),
                },
                "stage_summaries": {
                    "downloads": {"downloaded": 1, "total": 1, "reused": 0},
                    "operator_view": {
                        "coverage_fields": ["status"],
                        "coverage_descriptions": {"status": "Current status"},
                        "coverage_goal": 0.75,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        DiscoveryEngine,
        "run",
        lambda _self, _request: SimpleNamespace(
            manifest_path=manifest,
            documents_dir=documents,
            run_id="run-1",
            curated_dir=curated,
            curated_count=1,
            review_index_path=review,
        ),
    )
    monkeypatch.setattr(
        "psweep.cli.commands_discover.create_discovery_live_dashboard",
        lambda **_kwargs: (None, None),
    )

    result = CliRunner().invoke(discover, ["--domain", "fixture", "--query", "fixture"])

    assert result.exit_code == 0, result.output
    assert "Read-only operator view" in result.output
    assert "Currently active." in result.output
    assert "1/1 — goal met" in result.output
    assert str(review) in result.output


@pytest.mark.parametrize("target_count", [10, 100_000])
def test_operator_view_projects_many_targets_and_reads_carried_contract_once(
    monkeypatch, tmp_path, target_count
):
    domain = tmp_path / "discovered"
    runs = domain / "runs"
    current = runs / "current"
    previous = runs / "previous"
    current.mkdir(parents=True)
    previous.mkdir()
    review = current / "review.csv"
    review.write_text("relative_path,human_decision\n", encoding="utf-8")
    contract = {
        "coverage_fields": ["status", "scope", "date", "cost"],
        "coverage_descriptions": {
            field: field.title() for field in ("status", "scope", "date", "cost")
        },
        "coverage_goal": 0.75,
    }
    (previous / "manifest.json").write_text(
        json.dumps({"stage_summaries": {"operator_view": contract}}),
        encoding="utf-8",
    )
    index = domain / "download_index.csv"
    with index.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "run_id",
                "target_id",
                "target_label",
                "relative_path",
                "review_is_primary",
                "review_evidence",
                "curated_selected",
            ],
        )
        writer.writeheader()
        writer.writerows(
            {
                "run_id": "previous",
                "target_id": f"target-{index}",
                "target_label": f"Target {index}",
                "relative_path": f"target-{index}/permit.html",
                "review_is_primary": "True",
                "review_evidence": json.dumps({"coverage": {}}),
                "curated_selected": "True",
            }
            for index in range(target_count)
        )
    manifest_path = current / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "run_id": "current",
                "errors": [],
                "downloads": [],
                "lineage": {
                    "domain_dir": str(domain),
                    "review_index_csv": str(review),
                },
                "stage_summaries": {
                    "operator_view": contract,
                    "acceptance_metrics": {
                        "unknown_target_discovery": {
                            "targets": [
                                {
                                    "target_id": f"target-{index}",
                                    "target_label": f"Target {index}",
                                }
                                for index in range(target_count)
                            ]
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    original = operator_view._run_contract
    contract_reader = Mock(wraps=original)
    monkeypatch.setattr(operator_view, "_run_contract", contract_reader)

    output = operator_view.render_operator_view(manifest_path)

    assert output.count("0/4 — short; missing") == target_count
    assert "Full audit:" in output
    contract_reader.assert_called_once_with(
        domain, "previous", json.loads(manifest_path.read_text())
    )


def test_operator_view_lists_every_exception_and_override_with_its_audit_pointer(tmp_path):
    domain = tmp_path / "discovered"
    run = domain / "runs" / "run-1"
    documents = run / "documents"
    documents.mkdir(parents=True)
    for name in ("kept.pdf", "rejected.pdf", "routine.pdf", "mirror.pdf"):
        (documents / name).write_bytes(name.encode())

    def record(name, **fields):
        return {
            "target_id": "target-1",
            "target_label": "Example target",
            "status": "downloaded",
            "relative_path": name,
            "path": str(documents / name) if name else "",
            "url": f"https://source.test/{name}",
            **fields,
        }

    downloads = [
        record("kept.pdf", human_decision="keep", review_selected=False),
        record("rejected.pdf", human_decision="reject", review_selected=True),
        record("pruned-reject.pdf", human_decision="reject", review_selected=True),
        record(
            "unverifiable.pdf",
            review_failed=True,
            review_unverifiable=True,
            review_error="review unverifiable: ungrounded quote",
        ),
        record("held.pdf", eligibility_state="held", eligibility_reason="password required"),
        record("scan.pdf", status="skipped_unreadable", reason="no extractable text"),
        record(
            "", status="failed", url="https://source.test/busy", error="HTTP 503", retryable=True
        ),
        record("", status="failed", url="https://source.test/gone", error="HTTP 404"),
        record("routine.pdf", review_selected=False),
        record("mirror.pdf", review_selected=False, review_redundant=True),
    ]
    review = run / "review.csv"
    review.write_text(
        "relative_path,human_decision\n"
        "kept.pdf,keep\nrejected.pdf,reject\npruned-reject.pdf,reject\n"
        "unverifiable.pdf,\nheld.pdf,\nroutine.pdf,\nmirror.pdf,\n",
        encoding="utf-8",
    )
    review_before = review.read_bytes()
    (domain / "download_index.csv").write_text(
        "run_id,target_id,relative_path,url,curated_selected\n"
        "run-1,target-1,kept.pdf,https://source.test/kept.pdf,True\n",
        encoding="utf-8",
    )
    manifest_path = run / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "errors": [],
                "downloads": downloads,
                "lineage": {"domain_dir": str(domain), "review_index_csv": str(review)},
                "stage_summaries": {
                    "operator_view": {},
                    "acceptance_metrics": {
                        "unknown_target_discovery": {
                            "targets": [
                                {
                                    "target_index": 0,
                                    "target_id": "target-1",
                                    "target_label": "Example target",
                                    "source_status": "pending",
                                    "pending_reasons": ["download_provider"],
                                }
                            ]
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    lines = operator_view.render_operator_view(manifest_path).splitlines()

    expected = {
        "kept.pdf": ("manual keep", "original bytes available", "ledger row kept.pdf"),
        "rejected.pdf": ("manual reject", "original bytes available", "ledger row rejected.pdf"),
        "pruned-reject.pdf": (
            "manual reject",
            "original bytes unavailable",
            "ledger row pruned-reject.pdf",
        ),
        "unverifiable.pdf": (
            "ungrounded quote",
            "original bytes unavailable",
            "ledger row unverifiable.pdf",
        ),
        "held.pdf": ("password required", "original bytes unavailable", "ledger row held.pdf"),
        "scan.pdf": ("no extractable text", "original bytes unavailable", "manifest downloads[5]"),
        "busy": ("HTTP 503", "original bytes unavailable", "manifest downloads[6]"),
        "gone": ("HTTP 404", "original bytes unavailable", "manifest downloads[7]"),
    }
    for name, parts in expected.items():
        matches = [line for line in lines if line.endswith(parts[-1])]
        assert len(matches) == 1, (name, lines)
        assert f"https://source.test/{name}" in matches[0]
        assert all(part in matches[0] for part in parts), matches[0]
    assert "Manual overrides: 3" in lines
    assert "Outstanding exceptions: 5" in lines
    assert "- Example target: download_provider" in lines
    assert not any("routine.pdf" in line for line in lines)
    assert "Routine source mirrors grouped: 1" in lines
    assert not any("human rejects grouped" in line for line in lines)
    assert review.read_bytes() == review_before


def test_stream_failure_does_not_leave_final_document(monkeypatch, tmp_path):
    """Interrupted downloads cannot leave partial files for later discovery."""

    class BrokenStream(FakeResponse):
        def iter_content(self, chunk_size=65536):
            yield b"partial"
            raise OSError("stream disconnected")

    response = BrokenStream(url="https://example.org/doc.pdf")
    response.close = Mock()
    monkeypatch.setattr("psweep.discovery.network.request_get", Mock(return_value=response))
    request = DiscoveryRequest(
        domain="fixture",
        sources=[],
        dry_run=False,
        robots_policy_mode="ignore",
        tos_policy_mode="ignore",
    )
    _, record, error, saved, _ = DiscoveryEngine()._download_single_candidate(
        idx=0,
        candidate=make_candidate(response.url),
        request=request,
        documents_dir=tmp_path,
        ssl_verify=True,
        retry_policy={
            "max_attempts": 1,
            "initial_backoff_seconds": 0,
            "max_backoff_seconds": 0,
        },
        rate_limiter=None,
    )
    assert record["status"] == "failed" and error and not saved
    assert not list(tmp_path.rglob("*.pdf"))
    response.close.assert_called_once()
