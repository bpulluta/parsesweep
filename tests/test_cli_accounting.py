"""Offline tests for the retained-history accounting command."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from psweep.cli.main import cli
from psweep.workspace import Workspace


@pytest.mark.parametrize("write", [False, True])
def test_accounting_uses_local_evidence_without_mutating_it(tmp_path, monkeypatch, write):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    manifest = workspace.discovered / "runs" / "r1" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                "run_id": "r1",
                "status": "completed",
                "stage_summaries": {"attempt_budget": {"search_calls": 2}},
            }
        )
    )
    workspace.compiled.mkdir()
    (workspace.compiled / "widgets.csv").write_text("previous,export\n")
    (workspace.compiled / "widgets.xlsx").write_bytes(b"previous spreadsheet")
    report = workspace.compiled / "run_accounting.json"
    report.write_text("stale snapshot")

    def unexpected(*args, **kwargs):
        pytest.fail("Accounting must not load configuration or execute a pipeline stage")

    for target in (
        "psweep.config.runtime_config_loader.load_runtime_config_file",
        "psweep.extraction.llm_client.LLMClient.__init__",
        "psweep.discovery.connectors.serpapi_seeker.SerpApiSeeker.discover",
        "psweep.discovery.engine.DiscoveryEngine.run",
        "psweep.compilation.data_compiler.DataCompiler.export",
        "socket.create_connection",
        "socket.getaddrinfo",
        "socket.socket.connect",
    ):
        monkeypatch.setattr(target, unexpected)

    def snapshot():
        return {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in workspace.root.rglob("*")
            if path.is_file()
        }

    before = snapshot()
    result = CliRunner().invoke(cli, ["accounting", "widgets", *(["--write"] if write else [])])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["accounting_version"] == "4.0.0"
    assert payload["stages"]["discovery"]["activity"]["search_api"]["live_attempts"] == 2
    assert payload["summary"]["llm"]["cost_usd"] is None
    after = snapshot()
    if write:
        assert json.loads(report.read_text()) == payload
        assert after.pop(report) != before.pop(report)
    assert after == before
    assert not (tmp_path / "config").exists()


@pytest.mark.parametrize("domain", ["..", ".", "", "../outside", "x/y", "x\\y", "/tmp/outside"])
def test_accounting_rejects_non_domain_paths(tmp_path, monkeypatch, domain):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["accounting", domain, "--write"])
    assert result.exit_code == 2, result.output
    assert "must be a single directory name" in result.output
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize(
    "part", ["root", "compiled", "discovered", "extracted", "reconciliation_cache"]
)
def test_accounting_rejects_redirected_workspace_paths(tmp_path, monkeypatch, part):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    outside = tmp_path / "outside"
    outside.mkdir()
    destination = getattr(workspace, part)
    destination.parent.mkdir(parents=True)
    destination.symlink_to(outside, target_is_directory=True)
    result = CliRunner().invoke(cli, ["accounting", "widgets", "--write"])
    assert result.exit_code == 1, result.output
    assert "workspace path" in result.output
    assert not list(outside.iterdir())


def test_accounting_write_replaces_report_symlink_without_touching_target(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    workspace.compiled.mkdir(parents=True)
    outside = tmp_path / "evidence.json"
    outside.write_text("unchanged")
    report = workspace.compiled / "run_accounting.json"
    report.symlink_to(outside)
    result = CliRunner().invoke(cli, ["accounting", "widgets", "--write"])
    assert result.exit_code == 0, result.output
    assert not report.is_symlink()
    assert json.loads(report.read_text()) == json.loads(result.stdout)
    assert outside.read_text() == "unchanged"


def test_accounting_write_failure_preserves_previous_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("widgets")
    workspace.compiled.mkdir(parents=True)
    report = workspace.compiled / "run_accounting.json"
    report.write_text("previous snapshot")

    def fail_replace(self, target):
        assert self.parent.resolve() == report.parent.resolve()
        assert target == report
        assert json.loads(self.read_text())["accounting_version"] == "4.0.0"
        raise OSError("replace failed")

    monkeypatch.setattr(type(report), "replace", fail_replace)
    result = CliRunner().invoke(cli, ["accounting", "widgets", "--write"])
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "replace failed" in result.stderr
    assert report.read_text() == "previous snapshot"
    assert list(report.parent.iterdir()) == [report]


def test_accounting_write_does_not_create_missing_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["accounting", "missing", "--write"])
    assert result.exit_code == 1, result.output
    assert "Domain directory not found" in result.output
    assert not (tmp_path / "outputs").exists()
