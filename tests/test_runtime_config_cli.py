import json
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from psweep.cli.main import cli
from psweep.workspace import Workspace


def _panel_text(output: str) -> str:
    """Join Rich panel lines so wrapped error messages can be matched."""
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", output).split())


def test_process_validate_config_with_run_yaml(tmp_path, schema_path):
    documents = tmp_path / "documents"
    documents.mkdir()
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"""
schema: {schema_path.as_posix()}
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["extract", str(documents), "--config", str(config_path), "--validate-config"],
    )

    assert result.exit_code == 0
    if result.output.strip():
        assert "Runtime config validation passed" in result.output


def test_process_validate_config_rejects_unknown_key(tmp_path, schema_path):
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"""
schema: {schema_path.as_posix()}
extraction:
  mystery_option: true
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "extract",
            "--config",
            str(config_path),
            "--validate-config",
        ],
    )

    assert result.exit_code != 0
    assert "unknown key 'extraction.mystery_option'" in _panel_text(result.output)


def test_compile_validate_config_quiet_returns_json(tmp_path, schema_path):
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"""
schema: {schema_path.as_posix()}
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["compile", "--config", str(config_path), "--validate-config", "-q"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] == "valid"
    assert payload["command"] == "compile"


def test_run_validate_config_only_passes_with_valid_runtime_config(tmp_path, schema_path):
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
extraction:
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["run", "--config", str(config_path), "--validate-config", "-q"],
    )
    assert result.exit_code == 0


@pytest.mark.parametrize("command", ["extract", "run"])
@pytest.mark.parametrize(
    "locator,error",
    [(None, "auto_locate.model is required"), ("primary", None), ("bad", "unsupported params")],
)
def test_locator_preflight(tmp_path, monkeypatch, schema_path, command, locator, error):
    import yaml

    monkeypatch.chdir(tmp_path)
    targeting = {"section_description": "the rate schedules"}
    if locator:
        targeting["model"] = locator
    config = {
        "domain": "demo",
        "schema": str(schema_path),
        "models": {
            "primary": {"model": "gpt-6.2-sol", "params": {"reasoning_effort": "max"}},
            "bad": {"model": "gpt-6.2-sol", "params": {"top_p": 0.9}},
        },
        "extraction": {"model": "primary", "pages": {"auto_locate": targeting}},
    }
    path = tmp_path / "run.yaml"
    path.write_text(yaml.safe_dump(config))
    with patch("psweep.pipeline.subprocess.run") as stage:
        result = CliRunner().invoke(cli, [command, "--config", str(path), "--validate-config"])
    stage.assert_not_called()
    assert result.exit_code == int(bool(error)), result.output
    assert (error or "validation passed") in " ".join(result.output.replace("│", "").split())


def test_run_validate_config_fails_on_unknown_keys(tmp_path, schema_path):
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
extraction:
  mystery_option: true
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["run", "--config", str(config_path), "--validate-config", "-q"],
    )
    assert result.exit_code != 0
    assert "unknown key 'extraction.mystery_option'" in _panel_text(result.output)


def test_run_fresh_delegates_safe_cleanup_to_extraction(tmp_path, monkeypatch, schema_path):
    """The parent run must not delete before its child preflight."""
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    extraction_dir = Workspace("demo").extracted
    extraction_dir.mkdir(parents=True)
    stale_record = extraction_dir / "stale.json"
    stale_record.write_text("{}", encoding="utf-8")

    config_path.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
extraction:
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    with patch(
        "psweep.pipeline.subprocess.run",
        return_value=SimpleNamespace(returncode=0),
    ):
        result = runner.invoke(
            cli,
            ["run", "--config", str(config_path), "--fresh", "--yes", "-q"],
        )

    assert result.exit_code == 0
    assert stale_record.read_text() == "{}"


def test_run_summary_counts_consolidated_curated(tmp_path, monkeypatch, schema_path):
    config_path = tmp_path / "run.yaml"
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("demo")
    workspace.extracted.mkdir(parents=True)

    config_path.write_text(
        f"""
domain: demo
discovery:
  targets:
    - label: t1
      query: q1
schema: {schema_path.as_posix()}
extraction:
""",
        encoding="utf-8",
    )

    latest_curated = workspace.latest / "curated"
    consolidated_curated = workspace.curated
    latest_curated.mkdir(parents=True)
    consolidated_curated.mkdir(parents=True)
    (latest_curated / "one.pdf").write_text("x", encoding="utf-8")
    (latest_curated / "two.pdf").write_text("x", encoding="utf-8")
    for idx in range(5):
        (consolidated_curated / f"old-{idx}.pdf").write_text("x", encoding="utf-8")

    runner = CliRunner()
    with patch(
        "psweep.pipeline.subprocess.run",
        return_value=SimpleNamespace(returncode=0),
    ):
        result = runner.invoke(
            cli,
            ["run", "--config", str(config_path), "--yes"],
        )

    assert result.exit_code == 0
    assert re.search(r"Documents found\s+5", result.output) is not None


TARGETS = "{targets: [{label: t1, query: q1}]}"
SOURCES = "{sources: ['https://example.org/a.pdf']}"
NEEDS_TARGETS = "--target-limit requires discovery.targets"
NO_FRESH = "--target-limit cannot be combined with --fresh"


@pytest.mark.parametrize(
    ("discovery", "argv", "message"),
    [
        (SOURCES, ["run", "-n", "1"], NEEDS_TARGETS),
        (SOURCES, ["run", "--skip-discover", "-n", "1"], NEEDS_TARGETS),
        (SOURCES, ["discover", "--target-limit", "1"], NEEDS_TARGETS),
        (SOURCES, ["extract", "--target-limit", "1"], NEEDS_TARGETS),
        (TARGETS, ["run", "-n", "1", "--fresh"], NO_FRESH),
        (TARGETS, ["run", "--skip-discover", "-n", "1", "--fresh"], NO_FRESH),
        (TARGETS, ["discover", "--target-limit", "1", "--fresh"], NO_FRESH),
        (TARGETS, ["extract", "--target-limit", "1", "--fresh"], NO_FRESH),
        (
            TARGETS,
            ["run", "--skip-discover", "--skip-extract", "-n", "1"],
            "--target-limit needs a discover or extract stage",
        ),
    ],
)
def test_target_limit_rejects_runs_it_cannot_scope(
    tmp_path, monkeypatch, schema_path, discovery, argv, message
):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"domain: demo\nschema: {schema_path.as_posix()}\ndiscovery: {discovery}\nextraction:\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(cli, [*argv, "--config", str(config_path), "--validate-config"])
    assert result.exit_code == 1, result.output
    assert message in _panel_text(result.output)
    assert not (tmp_path / "outputs").exists()


def test_config_runtime_catalog_json_output():
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["config", "--show-runtime-catalog", "--format", "json"],
    )

    assert result.exit_code == 0
    catalog = json.loads(result.output)
    assert "extraction" in catalog
    assert "compilation" in catalog
    assert "discovery" in catalog


def test_discover_validate_config_with_run_yaml(tmp_path):
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        """
domain: geothermal_ordinances
discovery:
  sources:
    - https://example.org/docs
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["discover", "--config", str(config_path), "--validate-config"],
    )

    assert result.exit_code == 0
    assert "Runtime config validation passed" in result.output


def test_discover_dry_run_writes_manifest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "discover",
            "--domain",
            "demo",
            "--source",
            "https://example.org/docs",
            "--dry-run",
            "-q",
        ],
    )

    assert result.exit_code == 0
    assert list(Workspace("demo").discovered.glob("runs/*/manifest.json"))


def test_discover_dry_run_preserves_checkpoint(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    checkpoint_path = Workspace("demo").discovered / "checkpoint.json"
    checkpoint_path.parent.mkdir(parents=True)
    checkpoint_path.write_text('{"version": 1, "entries": {}}', encoding="utf-8")

    for extra in ([], ["--fresh"]):
        result = CliRunner().invoke(
            cli,
            [
                "discover",
                "--domain",
                "demo",
                "--source",
                "https://example.org/docs",
                "--dry-run",
                "-q",
                *extra,
            ],
        )
        assert result.exit_code == 0
        assert checkpoint_path.exists()


def _run_discover_and_capture_request(extra_args, tmp_path, monkeypatch):
    """Invoke `discover` with DiscoveryEngine.run patched to capture the request."""
    from unittest.mock import patch

    from psweep.discovery.engine import DiscoveryResult

    monkeypatch.chdir(tmp_path)
    captured = {}

    def _fake_run(self, request):
        captured["request"] = request
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {
                    "status": "dry_run",
                    "errors": [],
                    "notes": [],
                }
            )
        )
        return DiscoveryResult(
            run_id="test",
            manifest_path=tmp_path / "manifest.json",
            documents_dir=tmp_path / "docs",
            dry_run=True,
        )

    with patch("psweep.discovery.engine.DiscoveryEngine.run", _fake_run):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "discover",
                "--domain",
                "demo",
                "--source",
                "https://example.org/docs",
                "-q",
                *extra_args,
            ],
        )
    return result, captured.get("request")


def test_discover_defaults_to_skip_existing(tmp_path, monkeypatch):
    result, request = _run_discover_and_capture_request([], tmp_path, monkeypatch)
    assert result.exit_code == 0
    assert request is not None
    assert request.fresh is False
    assert request.retention_documents == "all"


def test_discover_fresh_flag_sets_request_fresh(tmp_path, monkeypatch):
    result, request = _run_discover_and_capture_request(["--fresh"], tmp_path, monkeypatch)
    assert result.exit_code == 0
    assert request is not None
    assert request.fresh is True


def test_discover_config_retention_documents_flows_to_request(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        """
domain: demo
discovery:
  sources:
    - https://example.org/docs
  retention:
    documents: none
""",
        encoding="utf-8",
    )

    from unittest.mock import patch

    from psweep.discovery.engine import DiscoveryResult

    captured = {}

    def _fake_run(self, request):
        captured["request"] = request
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {
                    "status": "dry_run",
                    "errors": [],
                    "notes": [],
                }
            )
        )
        return DiscoveryResult(
            run_id="test",
            manifest_path=tmp_path / "manifest.json",
            documents_dir=tmp_path / "docs",
            dry_run=True,
        )

    with patch("psweep.discovery.engine.DiscoveryEngine.run", _fake_run):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["discover", "--config", str(config_path), "-q"],
        )

    assert result.exit_code == 0
    assert captured["request"].retention_documents == "none"


def test_run_preflight_rejects_none_retention_with_extract_compile(
    tmp_path, monkeypatch, schema_path
):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"""
domain: demo
discovery:
  sources:
    - https://example.org/docs
  retention:
    documents: none
schema: {schema_path.as_posix()}
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["run", "--config", str(config_path), "--yes"],
    )

    assert result.exit_code != 0
    assert "discovery.retention.documents 'none'" in result.output


def test_extract_fresh_preserves_output_when_input_path_missing(tmp_path, monkeypatch):
    """Missing source inputs cannot delete prior extraction records."""
    monkeypatch.chdir(tmp_path)
    workspace = Workspace("demo")
    workspace.extracted.mkdir(parents=True)
    stale_record = workspace.extracted / "stale.json"
    stale_record.write_text("{}", encoding="utf-8")

    schema_path = tmp_path / "schema.json"
    schema_path.write_text(
        '{"$metadata":{"extraction":{"main_data_array":"items"},"identity":{"deduplication":{"key_fields":["name"],"ignore_fields":[]}}}}',
        encoding="utf-8",
    )
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["extract", "--config", str(config_path), "--fresh"],
    )

    assert result.exit_code != 0
    assert stale_record.read_text() == "{}"
    assert "Documents path not found" in result.output


def test_discover_target_limit_slices_configured_targets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        """
domain: demo
discovery:
  targets:
    - label: one
      query: first
    - label: two
      query: second
    - label: three
      query: third
""",
        encoding="utf-8",
    )

    from unittest.mock import patch

    from psweep.discovery.engine import DiscoveryResult

    captured = {}

    def _fake_run(self, request):
        captured["request"] = request
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {
                    "status": "dry_run",
                    "errors": [],
                    "notes": [],
                }
            )
        )
        return DiscoveryResult(
            run_id="test",
            manifest_path=tmp_path / "manifest.json",
            documents_dir=tmp_path / "docs",
            dry_run=True,
        )

    with patch("psweep.discovery.engine.DiscoveryEngine.run", _fake_run):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "discover",
                "--config",
                str(config_path),
                "--target-limit",
                "2",
                "-q",
            ],
        )

    assert result.exit_code == 0
    request = captured["request"]
    assert request.targets is not None
    assert len(request.targets) == 2
    assert [row["label"] for row in request.targets] == ["one", "two"]


def test_discover_validate_config_accepts_retention_documents(tmp_path):
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        """
domain: demo
discovery:
  sources:
    - https://example.org/docs
  retention:
    documents: curated
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["discover", "--config", str(config_path), "--validate-config", "-q"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["resolved"]["retention_documents"] == "curated"


def test_discover_validate_config_rejects_unknown_retention_keys(tmp_path):
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        """
domain: demo
discovery:
  sources:
    - https://example.org/docs
  retention:
    documents: curated
    unknown: true
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "discover",
            "--config",
            str(config_path),
            "--validate-config",
            "-q",
        ],
    )

    assert result.exit_code != 0
    assert "unknown key 'discovery.retention.unknown'" in _panel_text(result.output)


def test_discover_dry_run_flag_flows_to_request(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        """
domain: demo
discovery:
  sources:
    - https://example.org/docs
""",
        encoding="utf-8",
    )

    from unittest.mock import patch

    from psweep.discovery.engine import DiscoveryResult

    captured = {}

    def _fake_run(self, request):
        captured["request"] = request
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {
                    "status": "dry_run",
                    "errors": [],
                    "notes": [],
                }
            )
        )
        return DiscoveryResult(
            run_id="test",
            manifest_path=tmp_path / "manifest.json",
            documents_dir=tmp_path / "docs",
            dry_run=request.dry_run,
        )

    with patch("psweep.discovery.engine.DiscoveryEngine.run", _fake_run):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["discover", "--config", str(config_path), "--dry-run", "-q"],
        )

    assert result.exit_code == 0
    assert captured["request"].dry_run is True


def test_discover_effective_config_shows_config_key_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        """
domain: fixture
discovery:
  queries: [records]
  search:
    max_results: 7
  selection:
    max_per_target: 2
""",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli,
        [
            "discover",
            "--config",
            str(config_path),
            "--show-effective-config",
            "--validate-config",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    output = _panel_text(result.output)
    assert "discovery.search.max_results" in output
    assert "discovery.selection.max_per_target" in output
    assert "seeker_max_results" not in output
    assert "selection_primary_per_target" not in output


def test_discover_effective_config_shows_defaults_with_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text(
        "domain: fixture\ndiscovery:\n  queries: [records]\n  search:\n    max_results: 7\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli,
        ["discover", "--config", str(config_path), "--show-effective-config", "--validate-config"],
    )
    assert result.exit_code == 0, result.output
    output = " ".join(_panel_text(result.output).split())
    assert "discovery.search.cache True (default)" in output
    assert "discovery.selection.max_per_target 1 (default)" in output
    assert "discovery.runtime.max_search_calls none (default)" in output
    assert "discovery.search.max_results 7 (config)" in output


def test_extract_effective_config_shows_defaults_and_config_values(
    tmp_path, schema_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text("domain: demo\nextraction:\n  max_context: 1000\n", encoding="utf-8")
    result = CliRunner().invoke(
        cli,
        ["extract", "--config", str(config_path), "--show-effective-config", "--validate-config"],
    )
    assert result.exit_code == 0, result.output
    output = " ".join(_panel_text(result.output).split())
    assert "extraction.timeout_seconds 600 (default)" in output
    assert "extraction.max_context 1000 (config)" in output


def test_runtime_catalog_levels_for_re_levelled_keys():
    result = CliRunner().invoke(cli, ["config", "--show-runtime-catalog", "--format", "json"])
    assert result.exit_code == 0, result.output
    levels = {entry["name"]: entry["level"] for entry in json.loads(result.output)["discovery"]}
    assert levels["document_review"] == "optional"
    assert levels["retry_policy"] == "advanced"


def test_extract_validate_config_does_not_require_documents(tmp_path, schema_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "run.yaml"
    config_path.write_text("domain: demo\n", encoding="utf-8")
    assert schema_path.parent == tmp_path
    result = CliRunner().invoke(
        cli, ["extract", "--config", str(config_path), "--validate-config", "-q"]
    )
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "outputs").exists()
    real = CliRunner().invoke(cli, ["extract", "--config", str(config_path), "-q"])
    assert real.exit_code != 0
    assert "Documents path not found" in _panel_text(real.output)


def test_target_limit_help_is_worded_once():
    helps = {
        name: next(p.help for p in command.params if p.name == "target_limit")
        for name, command in cli.commands.items()
        if any(p.name == "target_limit" for p in command.params)
    }
    assert {"run", "discover", "extract"} <= set(helps)
    assert set(helps.values()) == {"Use only the first N targets (pilot runs)."}


def test_version_comes_from_installed_package_metadata():
    from importlib.metadata import version

    import psweep

    assert psweep.__version__ == version("psweep")
    assert not hasattr(psweep, "__author__") and not hasattr(psweep, "__license__")
    result = CliRunner().invoke(cli, ["--version"])
    assert result.exit_code == 0 and version("psweep") in result.output


def _template_domain(tmp_path):
    """The shipped four-stage TEMPLATE in a fresh domain without a schema."""
    from pathlib import Path

    template = Path(__file__).resolve().parents[1] / "config" / "TEMPLATE.yaml"
    domain = tmp_path / "config" / "my_domain"
    domain.mkdir(parents=True)
    (domain / "run.yaml").write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
    (domain / "targets.csv").write_text("name,state\nAlpha,CO\n", encoding="utf-8")
    return domain / "run.yaml"


def test_discover_ignores_downstream_stages_until_a_schema_exists(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = str(_template_domain(tmp_path))

    validated = CliRunner().invoke(cli, ["discover", "--config", config, "--validate-config"])
    assert validated.exit_code == 0, validated.output

    strict = CliRunner().invoke(cli, ["run", "--config", config, "--validate-config"])
    assert strict.exit_code == 1
    assert "needs a schema" in " ".join(strict.output.replace("│", "").split())


def test_validate_config_flag_runs_schema_aware_validation_checks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _template_domain(tmp_path)
    (config.parent / "schema.json").write_text(
        json.dumps(
            {
                "$metadata": {
                    "extraction": {"main_data_array": "items"},
                    "identity": {"deduplication": {"key_fields": ["feature"]}},
                },
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"feature": {"type": "string"}},
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config.write_text(
        config.read_text(encoding="utf-8")
        + "validation:\n  models: [secondary]\n  key_fields: [featur]\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(cli, ["validate", "--config", str(config), "--validate-config"])
    assert result.exit_code == 1
    assert "did you mean 'feature'" in " ".join(result.output.replace("│", "").split())


def test_template_restates_no_builtin_default(tmp_path):
    """Starter values are required keys or deliberate recommendations, never built-ins."""
    import yaml

    from psweep.config import config_defaults
    from psweep.config.discovery_config import resolve_discovery_section
    from psweep.utils.schema_metadata import DEFAULT_OUTPUT_FORMAT

    path = _template_domain(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    resolved = resolve_discovery_section(data["discovery"], str(path))
    defaults = config_defaults("discover")

    shared = {name: value for name, (value, _) in resolved.items() if name in defaults}
    assert shared, "TEMPLATE overrides no built-in discovery default; the guard checks nothing"
    restated = {name: value for name, value in shared.items() if value == defaults[name]}
    assert not restated, f"TEMPLATE restates built-in defaults: {restated}"
    assert data["compilation"]["output"]["default_format"] != DEFAULT_OUTPUT_FORMAT
