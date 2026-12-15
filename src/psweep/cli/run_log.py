"""Plain-text per-invocation audit logs for CLI commands."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import os
from pathlib import Path
import shlex
import sys
import threading
import traceback

from rich.console import Console
from rich.control import Control
from rich.logging import RichHandler

from psweep.workspace import Workspace

RUN_LOG_ENV = "PSWEEP_RUN_LOG"
LOG_WIDTH = 160


def _utc_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _warning(stream, exc: OSError) -> None:
    stream.write(f"Audit log unavailable: {exc}\n")
    stream.flush()


class LineSink:
    """Write complete, redacted lines to a line-buffered UTF-8 file."""

    def __init__(
        self,
        path: Path,
        *,
        create: bool = True,
        warning: Callable[[OSError], None] | None = None,
    ):
        flags = os.O_WRONLY | os.O_APPEND
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        self._file = os.fdopen(
            os.open(path, flags, 0o600),
            "a",
            encoding="utf-8",
            buffering=1,
        )
        self._pending = ""
        self._lock = threading.Lock()
        self._warning = warning or (lambda exc: _warning(sys.stderr, exc))
        self._disabled = False
        self._closed = False

    def _write_line(self, line: str) -> None:
        from psweep.discovery.urls import redact_urls_in_text

        try:
            self._file.write(redact_urls_in_text(line) + "\n")
        except OSError as exc:
            self._disabled = True
            self._warning(exc)

    def write(self, text: str) -> int:
        """Buffer text until complete lines can be redacted and written."""
        with self._lock:
            if self._disabled or self._closed:
                return len(text)
            self._pending += text
            *lines, self._pending = self._pending.split("\n")
            for line in lines:
                self._write_line(line)
        return len(text)

    def flush(self) -> None:
        """Keep partial lines buffered until another write or close."""

    def close(self) -> None:
        """Write any pending partial line and close the underlying file."""
        with self._lock:
            if self._closed:
                return
            if not self._disabled and self._pending:
                self._write_line(self._pending)
                self._pending = ""
            try:
                self._file.close()
            except OSError as exc:
                if not self._disabled:
                    self._disabled = True
                    self._warning(exc)
            self._closed = True


class TeeConsole(Console):
    """Rich console that mirrors ordinary rendered output to an optional sink."""

    sink: Console | None = None

    def print(self, *objects, **kwargs) -> None:
        """Mirror non-control output before rendering it to the terminal."""
        if self.sink is not None and not any(isinstance(obj, Control) for obj in objects):
            self.sink.print(*objects, **kwargs)
        super().print(*objects, **kwargs)


class _StderrTee:
    def __init__(self, original, sink: LineSink):
        self._original = original
        self._sink = sink

    def write(self, text: str) -> int:
        written = self._original.write(text)
        self._sink.write(text)
        return written

    def __getattr__(self, name):
        return getattr(self._original, name)


class _BelowTerminalHandler(logging.Handler):
    """Capture warnings and exception traces hidden by the terminal log level."""

    def __init__(self, sink: LineSink, *, terminal_level: int):
        super().__init__()
        from psweep.utils.log_context import DocumentFormatter

        self._sink = sink
        self._terminal_level = terminal_level
        self.setFormatter(DocumentFormatter("%(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < self._terminal_level and (
            record.levelno >= logging.WARNING or record.exc_info
        ):
            self._sink.write(self.format(record) + "\n")


@dataclass
class _ActiveLog:
    path: Path
    owner: bool
    announce: bool
    started: datetime
    command: str
    line_sink: LineSink
    console_sink: Console
    original_stderr: object
    audit_handler: _BelowTerminalHandler | None
    original_psweep_level: int | None


_active: _ActiveLog | None = None


def _render_path(value: Path) -> str:
    resolved = value.resolve()
    try:
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def _field_value(value: object) -> str:
    if isinstance(value, Path):
        return _render_path(value)
    rendered = str(value)
    if any(char.isspace() for char in rendered):
        return '"' + rendered.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return rendered


def attach_run_log(
    command: str,
    *,
    domain: str | None,
    config_path: Path | str | None = None,
    announce: bool = True,
) -> None:
    """Open a command log, or append to the validated parent run log."""
    global _active  # noqa: PLW0603 - one CLI invocation owns the process-wide log

    if not domain:
        return
    if _active is not None:
        raise RuntimeError("An audit log is already active")

    logs_dir = Workspace(domain).logs
    original_stderr = sys.stderr
    warning_emitted = False

    def warn(exc: OSError) -> None:
        nonlocal warning_emitted
        if not warning_emitted:
            warning_emitted = True
            _warning(original_stderr, exc)

    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        owner = True
        log_path: Path | None = None
        handoff = os.environ.get(RUN_LOG_ENV)
        if handoff:
            try:
                parent_pid, handoff_path = handoff.split(":", 1)
                candidate = Path(handoff_path)
                if (
                    int(parent_pid) == os.getppid()
                    and candidate.is_absolute()
                    and candidate.parent.resolve() == logs_dir.resolve()
                    and candidate.is_file()
                ):
                    log_path = candidate
                    owner = False
            except (OSError, ValueError):
                pass

        if log_path is not None:
            line_sink = LineSink(log_path, create=False, warning=warn)
        else:
            for _ in range(5):
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                candidate = logs_dir / f"{stamp}-{command}.log"
                try:
                    line_sink = LineSink(candidate, warning=warn)
                except FileExistsError:
                    continue
                log_path = candidate
                break
            else:
                raise OSError("could not create a unique audit log after 5 attempts")
    except OSError as exc:
        warn(exc)
        return

    console_sink = Console(
        file=line_sink,
        width=LOG_WIDTH,
        force_terminal=False,
        color_system=None,
        highlight=False,
    )
    from psweep.cli.ui import console

    console.sink = console_sink
    sys.stderr = _StderrTee(original_stderr, line_sink)

    root_logger = logging.getLogger()
    rich_handler = next(
        (handler for handler in root_logger.handlers if isinstance(handler, RichHandler)),
        None,
    )
    audit_handler = None
    original_psweep_level = None
    if rich_handler is not None:
        audit_handler = _BelowTerminalHandler(
            line_sink,
            terminal_level=rich_handler.level,
        )
        root_logger.addHandler(audit_handler)
        psweep_logger = logging.getLogger("psweep")
        original_psweep_level = psweep_logger.level
        psweep_logger.setLevel(logging.DEBUG)

    started = datetime.now(UTC)
    _active = _ActiveLog(
        path=log_path,
        owner=owner,
        announce=announce,
        started=started,
        command=command,
        line_sink=line_sink,
        console_sink=console_sink,
        original_stderr=original_stderr,
        audit_handler=audit_handler,
        original_psweep_level=original_psweep_level,
    )

    if owner:
        from psweep import __version__
        from psweep.utils.file_io import artifact_sha256

        header = [
            (
                f"# psweep {__version__} | python {sys.version.split()[0]} | "
                f"cwd {Path.cwd().as_posix()}"
            ),
            f"# command: {shlex.join(sys.argv)}",
        ]
        if config_path is not None and Path(config_path).is_file():
            path = Path(config_path)
            try:
                digest = artifact_sha256(path)
            except OSError as exc:
                close_run_log(1, announce=False)
                warn(exc)
                return
            header.append(f"# config: {path.as_posix()} sha256={digest}")
        header.extend(
            [
                f"# domain: {domain}",
                f"# started: {_utc_timestamp()}",
            ]
        )
        for line in header:
            record(line)


def record(message: str) -> None:
    """Write a log-only line when a log is active."""
    if _active is not None:
        _active.line_sink.write(message + "\n")


def mark(message: str) -> None:
    """Write a timestamped stage marker to the active log."""
    record(f"== {_utc_timestamp()} {message} ==")


def record_result(stage: str, **fields: object) -> None:
    """Write a grep-friendly result line with the stage's identifiers and paths."""
    values = [f"{key}={_field_value(value)}" for key, value in fields.items() if value is not None]
    record(f"result {stage}" + (f" {' '.join(values)}" if values else ""))


def record_exception(exc: BaseException) -> None:
    """Write a formatted exception traceback to the active log."""
    if _active is not None:
        _active.line_sink.write("".join(traceback.format_exception(exc)))


def child_env() -> dict[str, str] | None:
    """Return a child environment when a run log is active."""
    if _active is None:
        return None
    env = dict(os.environ)
    env[RUN_LOG_ENV] = f"{os.getpid()}:{_active.path.resolve().as_posix()}"
    return env


def close_run_log(exit_code: int, *, announce: bool) -> None:
    """Finalize the active log and restore process-wide streams and handlers."""
    global _active  # noqa: PLW0603 - clear the process-wide active log

    active = _active
    if active is None:
        return

    if active.owner:
        duration = (datetime.now(UTC) - active.started).total_seconds()
        record(f"# finished: {_utc_timestamp()} exit={exit_code} duration={duration:.1f}s")
    else:
        mark(f"{active.command} exit={exit_code}")

    if active.audit_handler is not None:
        logging.getLogger().removeHandler(active.audit_handler)
    if active.original_psweep_level is not None:
        logging.getLogger("psweep").setLevel(active.original_psweep_level)

    sys.stderr = active.original_stderr
    from psweep.cli.ui import console

    console.sink = None
    active.line_sink.close()
    _active = None
    if active.owner and active.announce and announce:
        console.print(f"Log: {active.path}")
