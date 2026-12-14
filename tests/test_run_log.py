"""Tests for plain-text command audit log primitives."""

import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess  # noqa: S404 - runs a self-contained local fixture script
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import click
from click.testing import CliRunner
from rich.console import Console
from rich.control import Control
from rich.live import Live
from rich.panel import Panel

from psweep.cli import run_log
from psweep.cli.app import _PsweepGroup, cli
import psweep.cli.ui as ui_module


@pytest.fixture(autouse=True)
def close_active_log():
    yield
    run_log.close_run_log(1, announce=False)


def _write_validation_config(tmp_path, schema_path):
    (tmp_path / "ref.csv").write_text("key\n", encoding="utf-8")
    config = tmp_path / "run.yaml"
    config.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
discovery:
  sources:
    - https://example.test/docs
validation:
  references: [ref.csv]
  key_fields: [state, county]
""",
        encoding="utf-8",
    )
    return config


def _install_discovery_stub(
    monkeypatch,
    tmp_path,
    *,
    run_id="acq-demo-fixture",
    result_status="success",
    manifest_text=None,
    notes=None,
    errors=None,
):
    manifest_path = tmp_path / "outputs/demo/discovered/runs" / run_id / "manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    if manifest_text is None:
        manifest_path.write_text(
            json.dumps(
                {
                    "status": "success",
                    "run_id": run_id,
                    "notes": notes or [],
                    "errors": errors or [],
                    "downloads": [],
                    "stage_summaries": {},
                }
            ),
            encoding="utf-8",
        )
    else:
        manifest_path.write_text(manifest_text, encoding="utf-8")

    def fake_run(_engine, request):
        request.progress_callback(f"run: discovery started (run_id={run_id})")
        request.progress_callback("discovery fixture event")
        return SimpleNamespace(
            run_id=run_id,
            status=result_status,
            manifest_path=manifest_path,
            documents_dir=tmp_path / "downloads",
            curated_dir=None,
            curated_count=0,
            review_index_path=None,
        )

    monkeypatch.setattr("psweep.discovery.DiscoveryEngine.run", fake_run)
    monkeypatch.setattr(
        "psweep.cli.commands_discover.create_discovery_live_dashboard",
        lambda **_kwargs: (None, None),
    )
    return manifest_path


def _install_extraction_stub(monkeypatch, tmp_path, schema_path, *, failed=False):
    config = _write_validation_config(tmp_path, schema_path)
    doc_path = tmp_path / "input/document.txt"
    doc_path.parent.mkdir(parents=True)
    doc_path.write_text("fixture document", encoding="utf-8")
    output_dir = tmp_path / "outputs/demo/extracted"
    run_token = "f" * 32
    manifest_path = output_dir / "run_manifests" / f"{run_token}.manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({"run_id": f"run://{run_token}"}), encoding="utf-8")
    outcome = SimpleNamespace(
        status="failed" if failed else "success",
        manifest_path=manifest_path,
        output_dir=output_dir,
        withdrawn=[],
        successful=0 if failed else 1,
        failed=1 if failed else 0,
        total_items=0 if failed else 2,
        total_cost=0.0,
        unknown_cost_calls=0,
        exit_code=1 if failed else 0,
    )
    plan = {
        "documents": [doc_path],
        "pending": [doc_path],
        "reused": {},
        "llm": {"model": "fixture-model"},
        "output": output_dir,
    }

    monkeypatch.setattr(
        "psweep.cli.commands_extract._prepare_extraction",
        lambda *_args, **_kwargs: plan,
    )

    def execute(_plan, *, on_progress=None):
        if on_progress is not None:
            on_progress(doc_path, None)
            if failed:
                try:
                    raise RuntimeError("fixture extraction traceback")
                except RuntimeError:
                    logging.getLogger("psweep.pipeline").debug(
                        "Document extraction failed for %s",
                        doc_path,
                        exc_info=True,
                    )
                on_progress(doc_path, {"success": False, "error": "fixture extraction failed"})
            else:
                on_progress(doc_path, {"success": True, "items": 2})
        return outcome

    monkeypatch.setattr("psweep.cli.commands_extract._execute_extraction", execute)
    return config, manifest_path, outcome


def _write_compile_case(tmp_path):
    schema_path = tmp_path / "compile-schema.json"
    schema_path.write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {
                    "rows": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "state": {"type": "string"},
                                "county": {"type": "string"},
                            },
                        },
                    }
                },
                "$metadata": {
                    "extraction": {"main_data_array": "rows"},
                    "identity": {"deduplication": {"key_fields": ["state", "county"]}},
                },
            }
        ),
        encoding="utf-8",
    )
    config = tmp_path / "compile-run.yaml"
    config.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
compilation:
  output:
    default_format: csv
""",
        encoding="utf-8",
    )
    extracted = tmp_path / "outputs/demo/extracted"
    extracted.mkdir(parents=True, exist_ok=True)
    (extracted / "record.json").write_text(
        json.dumps(
            {
                "document": {
                    "source_url": "https://example.test/source",
                    "source_scope": "target",
                },
                "payload": {"rows": [{"state": "IA", "county": "Polk"}]},
            }
        ),
        encoding="utf-8",
    )
    return config


def test_line_sink_redacts_complete_lines_and_uses_private_file_mode(tmp_path):
    path = tmp_path / "audit.log"
    sink = run_log.LineSink(path)
    sink.write("https://x.test/a?api_key=SECRET&v=1\npartial")
    sink.close()

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text(encoding="utf-8") == "https://x.test/a?v=1\npartial\n"
    with pytest.raises(FileExistsError):
        run_log.LineSink(path)


def test_tee_console_mirrors_print_without_control_or_live_frames(tmp_path):
    terminal = Console(file=None, force_terminal=False)
    mirror = run_log.LineSink(tmp_path / "mirror.log")
    console = run_log.TeeConsole(file=terminal.file, force_terminal=False)
    console.sink = Console(
        file=mirror,
        width=run_log.LOG_WIDTH,
        force_terminal=False,
        color_system=None,
        highlight=False,
    )

    console.print("mirrored text")
    console.print(Control())
    with Live("live frame text", console=console, auto_refresh=False):
        pass
    mirror.close()

    content = (tmp_path / "mirror.log").read_text(encoding="utf-8")
    assert "mirrored text" in content
    assert "live frame text" not in content
    assert "\x1b" not in content


def test_attach_and_close_write_header_footer_and_restore_streams(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    original_stderr = sys.stderr
    console = ui_module.console

    run_log.attach_run_log("extract", domain="demo")
    active = run_log._active
    assert active is not None
    assert re.fullmatch(r"\d{8}T\d{12}Z-extract\.log", active.path.name)
    assert active.path.parent == Path("outputs/demo/logs")
    assert sys.stderr is not original_stderr
    assert console.sink is not None

    run_log.close_run_log(0, announce=False)

    content = active.path.read_text(encoding="utf-8")
    assert "# psweep " in content
    assert "# command: " in content
    assert "# domain: demo" in content
    assert "# started: " in content
    assert "# finished: " in content
    assert sys.stderr is original_stderr
    assert console.sink is None


def test_attach_ignores_falsy_domain_and_rejects_second_active_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_log.attach_run_log("extract", domain="")
    assert run_log._active is None
    assert not (tmp_path / "outputs").exists()

    run_log.attach_run_log("extract", domain="demo")
    with pytest.raises(RuntimeError, match="already active"):
        run_log.attach_run_log("compile", domain="demo")


def test_log_filename_collision_retries_without_overwriting(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logs_dir = tmp_path / "outputs/demo/logs"
    logs_dir.mkdir(parents=True)
    stamps = iter(
        [
            datetime(2026, 12, 14, 17, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 14, 17, 0, 0, 2, tzinfo=UTC),
        ]
    )

    class FixedDateTime:
        @staticmethod
        def now(_tz):
            return next(stamps, datetime(2026, 12, 14, 17, 0, 0, 2, tzinfo=UTC))

    first = logs_dir / "20261214T170000000001Z-extract.log"
    first.write_text("untouched\n", encoding="utf-8")
    monkeypatch.setattr(run_log, "datetime", FixedDateTime)

    run_log.attach_run_log("extract", domain="demo")

    assert first.read_text(encoding="utf-8") == "untouched\n"
    assert run_log._active is not None
    assert run_log._active.path.name == "20261214T170000000002Z-extract.log"


def test_record_result_formats_paths_quotes_values_and_skips_none(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_log.attach_run_log("extract", domain="demo")
    assert run_log._active is not None
    path = run_log._active.path

    run_log.record_result(
        "extract",
        status="success",
        manifest=Path("outputs/d/x.json"),
        skip=None,
    )
    run_log.record_result("discover", note="two words")
    run_log.close_run_log(0, announce=False)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert "result extract status=success manifest=outputs/d/x.json" in lines
    assert 'result discover note="two words"' in lines


def test_record_result_is_noop_without_active_log():
    assert run_log._active is None
    run_log.record_result("extract", status="success")
    run_log.record_exception(RuntimeError("not active"))


def test_non_owner_close_appends_stage_marker_without_footer(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logs_dir = tmp_path / "outputs/demo/logs"
    logs_dir.mkdir(parents=True)
    parent_log = logs_dir / "parent-run.log"
    parent_log.write_text("parent header\n", encoding="utf-8")
    monkeypatch.setenv(
        run_log.RUN_LOG_ENV,
        f"{os.getppid()}:{parent_log}",
    )

    run_log.attach_run_log("extract", domain="demo")
    assert run_log._active is not None
    assert not run_log._active.owner
    run_log.close_run_log(3, announce=True)

    content = parent_log.read_text(encoding="utf-8")
    assert "parent header\n" in content
    assert re.search(r"== \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ extract exit=3 ==", content)
    assert "# finished:" not in content
    assert "Log:" not in content


@pytest.mark.parametrize("handoff_case", ["wrong_parent", "other_domain", "missing_file"])
def test_invalid_handoff_creates_a_new_log(tmp_path, monkeypatch, handoff_case):
    monkeypatch.chdir(tmp_path)
    logs_dir = tmp_path / "outputs/demo/logs"
    logs_dir.mkdir(parents=True)
    target = logs_dir / "existing.log"
    target.write_text("existing\n", encoding="utf-8")
    parent_pid = os.getppid()
    handoff_path = target
    if handoff_case == "wrong_parent":
        parent_pid += 1
    elif handoff_case == "other_domain":
        handoff_path = tmp_path / "outputs/other/logs/existing.log"
        handoff_path.parent.mkdir(parents=True)
        handoff_path.write_text("existing\n", encoding="utf-8")
    else:
        handoff_path = logs_dir / "missing.log"
    monkeypatch.setenv(run_log.RUN_LOG_ENV, f"{parent_pid}:{handoff_path}")

    run_log.attach_run_log("extract", domain="demo")

    assert run_log._active is not None
    assert run_log._active.owner
    assert run_log._active.path != handoff_path
    assert run_log._active.path.parent == Path("outputs/demo/logs")


def test_below_terminal_handler_records_hidden_warnings_and_exception_traces(tmp_path):
    sink = run_log.LineSink(tmp_path / "records.log")
    handler = run_log._BelowTerminalHandler(sink, terminal_level=logging.ERROR)
    handler.handle(logging.makeLogRecord({"levelno": logging.WARNING, "msg": "hidden warning"}))

    warning_handler = run_log._BelowTerminalHandler(sink, terminal_level=logging.WARNING)
    warning_handler.handle(
        logging.makeLogRecord({"levelno": logging.WARNING, "msg": "shown warning"})
    )
    try:
        raise ValueError("trace detail")
    except ValueError:
        exc_info = sys.exc_info()
    warning_handler.handle(
        logging.makeLogRecord(
            {
                "levelno": logging.DEBUG,
                "msg": "hidden debug",
                "exc_info": exc_info,
            }
        )
    )
    sink.close()

    content = (tmp_path / "records.log").read_text(encoding="utf-8")
    assert "hidden warning" in content
    assert "shown warning" not in content
    assert "hidden debug" in content
    assert "ValueError: trace detail" in content


@pytest.mark.parametrize(
    ("outcome", "expected_exit"),
    [
        ("success", 0),
        ("exit", 3),
        ("click_exception", 1),
        ("runtime_error", 1),
    ],
)
def test_group_main_finalizes_log_for_every_exit(tmp_path, monkeypatch, outcome, expected_exit):
    monkeypatch.chdir(tmp_path)
    original_stderr = sys.stderr

    @click.command()
    def action():
        run_log.attach_run_log("extract", domain="demo")
        ui_module.console.print(Panel("panel content"))
        click.echo("warning from command", err=True)
        if outcome == "exit":
            raise click.exceptions.Exit(3)
        if outcome == "click_exception":
            raise click.ClickException("boom")
        if outcome == "runtime_error":
            raise RuntimeError("unexpected failure")

    group = _PsweepGroup(name="psweep")
    group.add_command(action)
    result = CliRunner().invoke(group, ["action"])

    logs = list((tmp_path / "outputs/demo/logs").glob("*.log"))
    assert len(logs) == 1
    content = logs[0].read_text(encoding="utf-8")
    assert "panel content" in content
    assert "warning from command" in content
    assert re.search(
        rf"# finished: .* exit={expected_exit} duration=\d+\.\d+s$",
        content,
        re.MULTILINE,
    )
    assert result.exit_code == expected_exit
    if outcome == "click_exception":
        assert "Error: boom" in content
    if outcome == "runtime_error":
        assert "RuntimeError: unexpected failure" in content
    assert sys.stderr is original_stderr
    assert ui_module.console.sink is None


def test_validate_sample_writes_one_standalone_log(tmp_path, monkeypatch, schema_path):
    monkeypatch.chdir(tmp_path)
    config = _write_validation_config(tmp_path, schema_path)
    sample_path = tmp_path / "validated" / "sample_1.csv"
    monkeypatch.setattr("psweep.validation.write_sample", lambda *args, **kwargs: sample_path)

    result = CliRunner().invoke(cli, ["validate", "--config", str(config), "--sample", "1"])

    assert result.exit_code == 0, result.output
    logs = list((tmp_path / "outputs/demo/logs").glob("*.log"))
    assert len(logs) == 1
    content = logs[0].read_text(encoding="utf-8")
    assert "# command: " in content
    assert "# config: " in content
    assert "# finished: " in content
    assert "Wrote " in content
    assert not any(line.startswith("result validate ") for line in content.splitlines())


@pytest.mark.parametrize("stage", ["discover", "extract", "compile", "validate"])
def test_validate_config_does_not_create_logs(tmp_path, monkeypatch, schema_path, stage):
    monkeypatch.chdir(tmp_path)
    config = _write_validation_config(tmp_path, schema_path)

    result = CliRunner().invoke(
        cli,
        [stage, "--config", str(config), "--validate-config", "-q"],
    )

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "outputs/demo/logs").exists()


def test_domain_override_places_log_under_override(tmp_path, monkeypatch, schema_path):
    monkeypatch.chdir(tmp_path)
    config = _write_validation_config(tmp_path, schema_path)
    monkeypatch.setattr(
        "psweep.validation.write_sample",
        lambda *args, **kwargs: tmp_path / "validated" / "sample_1.csv",
    )

    result = CliRunner().invoke(
        cli,
        [
            "validate",
            "--config",
            str(config),
            "--domain",
            "other",
            "--sample",
            "1",
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(list((tmp_path / "outputs/other/logs").glob("*.log"))) == 1
    assert not (tmp_path / "outputs/demo/logs").exists()


def test_extract_fresh_leaves_existing_log_in_place(tmp_path, monkeypatch, schema_path):
    monkeypatch.chdir(tmp_path)
    config = _write_validation_config(tmp_path, schema_path)
    curated = tmp_path / "outputs/demo/discovered/curated"
    curated.mkdir(parents=True)
    (curated / "source.txt").write_text("source text", encoding="utf-8")
    output = tmp_path / "outputs/demo/extracted"
    output.mkdir(parents=True)
    (output / "old.json").write_text("{}", encoding="utf-8")
    logs = tmp_path / "outputs/demo/logs"
    logs.mkdir(parents=True)
    existing_log = logs / "preserve.log"
    existing_log.write_text("keep\n", encoding="utf-8")

    def execute_fresh(plan, on_progress=None):
        output_dir = Path(plan["output"])
        if plan["fresh"] and plan["documents"]:
            shutil.rmtree(output_dir, ignore_errors=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(
            status="success",
            manifest_path=output_dir / "run_manifests" / "test.manifest.json",
            output_dir=output_dir,
            withdrawn=[],
            successful=1,
            failed=0,
            total_items=1,
            total_cost=0.0,
            unknown_cost_calls=0,
            exit_code=0,
        )

    monkeypatch.setattr("psweep.cli.commands_extract._execute_extraction", execute_fresh)

    result = CliRunner().invoke(
        cli,
        ["extract", "--config", str(config), "--fresh", "-q"],
    )

    assert result.exit_code == 0, result.output
    assert existing_log.read_text(encoding="utf-8") == "keep\n"
    assert not (output / "old.json").exists()
    assert len(list(logs.glob("*-extract.log"))) == 1


def test_compile_fresh_leaves_existing_log_in_place(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {
                    "rows": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "state": {"type": "string"},
                                "county": {"type": "string"},
                            },
                        },
                    }
                },
                "$metadata": {
                    "extraction": {"main_data_array": "rows"},
                    "identity": {"deduplication": {"key_fields": ["state", "county"]}},
                },
            }
        ),
        encoding="utf-8",
    )
    config = tmp_path / "run.yaml"
    config.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
compilation:
  output:
    default_format: csv
""",
        encoding="utf-8",
    )
    extracted = tmp_path / "outputs/demo/extracted"
    extracted.mkdir(parents=True)
    (extracted / "record.json").write_text(
        json.dumps(
            {
                "document": {"source_url": "https://example.test/source", "source_scope": "target"},
                "payload": {"rows": [{"state": "IA", "county": "Polk"}]},
            }
        ),
        encoding="utf-8",
    )
    compiled = tmp_path / "outputs/demo/compiled"
    compiled.mkdir(parents=True)
    (compiled / "old.csv").write_text("old\n", encoding="utf-8")
    logs = tmp_path / "outputs/demo/logs"
    logs.mkdir(parents=True)
    existing_log = logs / "preserve.log"
    existing_log.write_text("keep\n", encoding="utf-8")

    result = CliRunner().invoke(cli, ["compile", "--config", str(config), "--fresh", "-q"])

    assert result.exit_code == 0, result.output
    assert existing_log.read_text(encoding="utf-8") == "keep\n"
    assert not (compiled / "old.csv").exists()
    assert len(list(logs.glob("*-compile.log"))) == 1


def test_validate_fresh_leaves_existing_log_in_place(tmp_path, monkeypatch, schema_path):
    monkeypatch.chdir(tmp_path)
    config = _write_validation_config(tmp_path, schema_path)
    validated = tmp_path / "outputs/demo/validated"
    validated.mkdir(parents=True)
    (validated / "old.txt").write_text("old", encoding="utf-8")
    logs = tmp_path / "outputs/demo/logs"
    logs.mkdir(parents=True)
    existing_log = logs / "preserve.log"
    existing_log.write_text("keep\n", encoding="utf-8")

    def validate_fresh(*args, **kwargs):
        assert kwargs["fresh"]
        shutil.rmtree(validated, ignore_errors=True)
        validated.mkdir()
        return {"run": {"started_at": "2026-12-14T00:00:00Z"}, "gate": None}

    monkeypatch.setattr("psweep.validation.run_validation", validate_fresh)

    result = CliRunner().invoke(
        cli,
        ["validate", "--config", str(config), "--fresh", "-q"],
    )

    assert result.exit_code == 0, result.output
    assert existing_log.read_text(encoding="utf-8") == "keep\n"
    assert not (validated / "old.txt").exists()
    assert len(list(logs.glob("*-validate.log"))) == 1


def test_gc_apply_leaves_existing_log_in_place(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logs = tmp_path / "outputs/demo/logs"
    logs.mkdir(parents=True)
    existing_log = logs / "preserve.log"
    existing_log.write_text("keep\n", encoding="utf-8")
    orphan = tmp_path / "outputs/demo/discovered/runs/orphan"
    orphan.mkdir(parents=True)
    report = SimpleNamespace(orphaned_runs=[orphan])

    monkeypatch.setattr(
        "psweep.cli.commands_gc.GarbageCollector.report",
        lambda _collector: report,
    )

    def delete_orphan(_collector, _report):
        shutil.rmtree(orphan)
        return 1, 0

    monkeypatch.setattr(
        "psweep.cli.commands_gc.GarbageCollector.delete_orphaned_runs",
        delete_orphan,
    )

    result = CliRunner().invoke(cli, ["gc", "demo", "--apply", "--yes", "-q"])

    assert result.exit_code == 0, result.output
    assert not orphan.exists()
    assert existing_log.read_text(encoding="utf-8") == "keep\n"


def test_run_uses_one_log_and_hands_environment_to_each_stage(tmp_path, monkeypatch, schema_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(run_log.RUN_LOG_ENV, raising=False)
    config = tmp_path / "run.yaml"
    config.write_text(
        f"""
domain: demo
schema: {schema_path.as_posix()}
discovery:
  sources:
    - https://example.test/docs
""",
        encoding="utf-8",
    )
    calls = []

    def run_stage(command, *, check, env):
        calls.append((command, check, env))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("psweep.pipeline.subprocess.run", run_stage)
    before_env = dict(os.environ)

    result = CliRunner().invoke(
        cli,
        ["run", "--config", str(config), "--yes", "-q"],
    )

    assert result.exit_code == 0, result.output
    assert calls and all(check is False for _, check, _ in calls)
    logs = list((tmp_path / "outputs/demo/logs").glob("*-run.log"))
    assert len(logs) == 1
    for _, _, env in calls:
        handoff = env[run_log.RUN_LOG_ENV]
        pid, path = handoff.split(":", 1)
        assert pid == str(os.getpid())
        assert Path(path).is_absolute()
        assert Path(path).parent == (tmp_path / "outputs/demo/logs").resolve()
    assert os.environ.get(run_log.RUN_LOG_ENV) == before_env.get(run_log.RUN_LOG_ENV)
    content = logs[0].read_text(encoding="utf-8")
    assert re.search(
        r"== \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ stage 1/3: discover ==",
        content,
    )
    assert re.search(
        r"== \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ stage 2/3: extract ==",
        content,
    )
    assert re.search(
        r"== \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ stage 3/3: compile ==",
        content,
    )


def test_child_process_appends_to_parent_run_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(run_log.RUN_LOG_ENV, raising=False)
    run_log.attach_run_log("run", domain="demo")
    assert run_log._active is not None
    parent_path = run_log._active.path
    child_env = run_log.child_env()
    script = tmp_path / "append_log.py"
    script.write_text(
        """from psweep.cli.run_log import attach_run_log, close_run_log, record
attach_run_log('extract', domain='demo')
record('child record')
close_run_log(7, announce=True)
""",
        encoding="utf-8",
    )

    child = subprocess.run(  # noqa: S603 - local interpreter runs the fixture script
        [sys.executable, str(script)],
        check=False,
        capture_output=True,
        text=True,
        env=child_env,
    )
    run_log.close_run_log(0, announce=False)

    assert child.returncode == 0, child.stderr
    assert child.stdout == ""
    assert "Log:" not in child.stderr
    assert list((tmp_path / "outputs/demo/logs").glob("*.log")) == [parent_path.resolve()]
    content = parent_path.read_text(encoding="utf-8")
    assert "child record" in content
    assert re.search(
        r"== \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ extract exit=7 ==",
        content,
    )
    assert "# finished:" in content


def test_child_env_is_none_without_active_log():
    assert run_log.child_env() is None


@pytest.mark.parametrize("quiet", [True, False])
def test_discovery_result_round_trips_to_manifest(tmp_path, monkeypatch, quiet):
    monkeypatch.chdir(tmp_path)
    _install_discovery_stub(monkeypatch, tmp_path)
    if not quiet:
        monkeypatch.setattr(
            "psweep.cli.commands_discover.create_discovery_live_dashboard",
            lambda **_kwargs: (None, None),
        )
    args = [
        "discover",
        "--domain",
        "demo",
        "--source",
        "https://example.test/docs",
        "--dry-run",
    ]
    if quiet:
        args.append("-q")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    log_path = next((tmp_path / "outputs/demo/logs").glob("*-discover.log"))
    content = log_path.read_text(encoding="utf-8")
    result_line = next(line for line in content.splitlines() if line.startswith("result discover "))
    logged_manifest = re.search(r"\bmanifest=(\S+)", result_line)
    started_id = re.search(r"run: discovery started \(run_id=(\S+)\)", content)
    assert logged_manifest is not None
    assert started_id is not None
    manifest = json.loads(Path(logged_manifest.group(1)).read_text(encoding="utf-8"))
    assert manifest["run_id"] == started_id.group(1)
    assert started_id.group(1) in result_line


def test_quiet_discovery_logs_all_notes_and_errors_not_shown_in_terminal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    notes = [f"full note {index}" for index in range(7)]
    errors = [
        {
            "stage": "download",
            "target_label": f"target-{index}",
            "message": f"full error {index}",
        }
        for index in range(8)
    ]
    manifest_path = _install_discovery_stub(
        monkeypatch,
        tmp_path,
        notes=notes,
        errors=errors,
    )

    result = CliRunner().invoke(
        cli,
        [
            "discover",
            "--domain",
            "demo",
            "--source",
            "https://example.test/docs",
            "-q",
        ],
    )

    assert result.exit_code == 1
    assert result.output.strip() == str(manifest_path)
    content = next((tmp_path / "outputs/demo/logs").glob("*-discover.log")).read_text(
        encoding="utf-8"
    )
    assert "run: discovery started (run_id=acq-demo-fixture)" in content
    assert "discovery fixture event" in content
    for note in notes:
        assert note in content
        assert note not in result.output
    for index in range(len(errors)):
        formatted = f"download [target-{index}]: full error {index}"
        assert formatted in content
        assert formatted not in result.output


def test_discovery_result_is_logged_before_malformed_manifest_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manifest_path = _install_discovery_stub(
        monkeypatch,
        tmp_path,
        manifest_text="{malformed",
    )

    result = CliRunner().invoke(
        cli,
        [
            "discover",
            "--domain",
            "demo",
            "--source",
            "https://example.test/docs",
            "-q",
        ],
    )

    assert result.exit_code == 1
    content = next((tmp_path / "outputs/demo/logs").glob("*-discover.log")).read_text(
        encoding="utf-8"
    )
    assert "result discover run_id=acq-demo-fixture status=success" in content
    assert f"manifest={manifest_path.relative_to(tmp_path).as_posix()}" in content


def test_reused_discovery_logs_existing_manifest_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manifest_path = _install_discovery_stub(
        monkeypatch,
        tmp_path,
        result_status="reused",
    )

    result = CliRunner().invoke(
        cli,
        [
            "discover",
            "--domain",
            "demo",
            "--source",
            "https://example.test/docs",
            "-q",
        ],
    )

    assert result.exit_code == 0, result.output
    content = next((tmp_path / "outputs/demo/logs").glob("*-discover.log")).read_text(
        encoding="utf-8"
    )
    assert (
        "result discover run_id=acq-demo-fixture status=reused "
        f"manifest={manifest_path.relative_to(tmp_path).as_posix()}"
    ) in content
    assert manifest_path.is_file()


@pytest.mark.parametrize("quiet", [True, False])
def test_extract_result_round_trips_to_manifest(tmp_path, monkeypatch, schema_path, quiet):
    monkeypatch.chdir(tmp_path)
    config, manifest_path, outcome = _install_extraction_stub(
        monkeypatch,
        tmp_path,
        schema_path,
    )
    args = ["extract", "--config", str(config)]
    if quiet:
        args.append("-q")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == outcome.exit_code, result.output
    content = next((tmp_path / "outputs/demo/logs").glob("*-extract.log")).read_text(
        encoding="utf-8"
    )
    result_line = next(line for line in content.splitlines() if line.startswith("result extract "))
    manifest_value = re.search(r"\bmanifest=(\S+)", result_line)
    assert manifest_value is not None
    manifest = json.loads(Path(manifest_value.group(1)).read_text(encoding="utf-8"))
    run_token = manifest["run_id"].removeprefix("run://")
    assert run_token in result_line
    assert Path(manifest_value.group(1)) == manifest_path.relative_to(tmp_path)


def test_quiet_extract_logs_document_failure_and_traceback(tmp_path, monkeypatch, schema_path):
    monkeypatch.chdir(tmp_path)
    config, _manifest_path, outcome = _install_extraction_stub(
        monkeypatch,
        tmp_path,
        schema_path,
        failed=True,
    )

    result = CliRunner().invoke(cli, ["extract", "--config", str(config), "-q"])

    assert result.exit_code == outcome.exit_code
    assert "fixture extraction failed" not in result.output
    content = next((tmp_path / "outputs/demo/logs").glob("*-extract.log")).read_text(
        encoding="utf-8"
    )
    assert "FAILED document.txt: fixture extraction failed" in content
    assert "Traceback (most recent call last)" in content
    assert "RuntimeError: fixture extraction traceback" in content


@pytest.mark.parametrize("quiet", [True, False])
def test_compile_result_round_trips_to_manifest(tmp_path, monkeypatch, quiet):
    monkeypatch.chdir(tmp_path)
    config = _write_compile_case(tmp_path)
    args = ["compile", "--config", str(config)]
    if quiet:
        args.append("-q")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    content = next((tmp_path / "outputs/demo/logs").glob("*-compile.log")).read_text(
        encoding="utf-8"
    )
    assert "✓ No duplicates found" in content
    result_line = next(line for line in content.splitlines() if line.startswith("result compile "))
    manifest_value = re.search(r"\bmanifest=(\S+)", result_line)
    assert manifest_value is not None
    manifest = json.loads(Path(manifest_value.group(1)).read_text(encoding="utf-8"))
    run_token = manifest["run_id"].removeprefix("compile://")
    assert run_token in result_line
    assert Path(manifest_value.group(1)).stem == f"{run_token}.manifest"


def test_normal_compile_failure_logs_traceback_only(tmp_path, monkeypatch):
    from psweep.compilation.data_compiler import DataCompiler

    monkeypatch.chdir(tmp_path)
    config = _write_compile_case(tmp_path)

    def fail_compile(_compiler, *_args, **_kwargs):
        raise ValueError("fixture compile traceback")

    monkeypatch.setattr(DataCompiler, "compile_from_directory", fail_compile)

    result = CliRunner().invoke(cli, ["compile", "--config", str(config)])

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "ValueError: fixture compile traceback" not in result.output
    content = next((tmp_path / "outputs/demo/logs").glob("*-compile.log")).read_text(
        encoding="utf-8"
    )
    assert "Traceback (most recent call last)" in content
    assert "ValueError: fixture compile traceback" in content
    failed_result = next(
        line for line in content.splitlines() if line.startswith("result compile ")
    )
    assert "status=failed" in failed_result
    failed_manifest = re.search(r"\bmanifest=(\S+)", failed_result)
    assert failed_manifest is not None
    assert (
        json.loads(Path(failed_manifest.group(1)).read_text(encoding="utf-8"))["status"]["result"]
        == "failed"
    )


@pytest.mark.parametrize("quiet", [True, False])
def test_validate_result_logs_summary_path_and_start_time(
    tmp_path, monkeypatch, schema_path, quiet
):
    monkeypatch.chdir(tmp_path)
    config = _write_validation_config(tmp_path, schema_path)
    summary = {"run": {"started_at": "2026-12-14T12:34:56Z"}, "gate": None}
    summary_path = tmp_path / "outputs/demo/validated/summary.json"

    def fake_validation(*_args, **_kwargs):
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
        return summary

    monkeypatch.setattr("psweep.validation.run_validation", fake_validation)
    monkeypatch.setattr(
        "psweep.validation.tables.leaderboard",
        lambda _summary, title: [title],
    )
    args = ["validate", "--config", str(config)]
    if quiet:
        args.append("-q")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    content = next((tmp_path / "outputs/demo/logs").glob("*-validate.log")).read_text(
        encoding="utf-8"
    )
    assert ("validate demo" in result.output.splitlines()) == (not quiet)
    assert ("validate demo" in content.splitlines()) == (not quiet)
    assert (
        "result validate started_at=2026-12-14T12:34:56Z "
        "summary=outputs/demo/validated/summary.json"
    ) in content
    assert json.loads(summary_path.read_text(encoding="utf-8"))["run"]["started_at"] in content
