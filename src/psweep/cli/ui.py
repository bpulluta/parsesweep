"""Rich UI design system for the ParseSweep CLI.

This module is the single source of truth for terminal presentation. Every
command renders through the primitives defined here so the whole tool reads as
one product: one theme, one set of icons, one divider, one way to show
key/value data, status, notes, outputs, and next steps.

Higher-level commands assemble these primitives through
``psweep.cli.run_view.RunView``, which enforces the section
contract (header -> config -> progress -> summary -> notes -> next steps).
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from rich.console import Console, RenderableType
from rich.markup import escape
from rich.panel import Panel
from rich.table import Column, Table
from rich import box
from rich.progress import (
    Progress,
    SpinnerColumn,
    BarColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TaskProgressColumn,
    MofNCompleteColumn,
)
from rich.prompt import Prompt, Confirm
from rich.syntax import Syntax
from rich.tree import Tree

from psweep.cli.run_log import TeeConsole
from psweep.extraction.llm_factory import DEFAULT_MODEL

# Global console instance shared by the whole CLI (and the logging RichHandler,
# so live displays and log records serialize onto one stream).
console = TeeConsole()

# A row is a (key, value) pair; callers may also pass a mapping.
Row = tuple[str, str]
Rows = Mapping[str, Any] | Sequence[Row]


class Verbosity(StrEnum):
    """Shared verbosity policy for every command in the CLI."""

    QUIET = "quiet"
    NORMAL = "normal"
    VERBOSE = "verbose"
    DEBUG = "debug"

    @classmethod
    def from_flags(
        cls, *, quiet: bool = False, verbose: bool = False, debug: bool = False
    ) -> "Verbosity":
        """Resolve a verbosity from mutually-exclusive CLI flags."""
        if quiet:
            return cls.QUIET
        if debug:
            return cls.DEBUG
        if verbose:
            return cls.VERBOSE
        return cls.NORMAL

    @property
    def shows_detail(self) -> bool:
        """True when expanded notes/diagnostics should be shown."""
        return self in {Verbosity.VERBOSE, Verbosity.DEBUG}

    @property
    def is_quiet(self) -> bool:
        """True when the QUIET verbosity level is active."""
        return self is Verbosity.QUIET


_ACTIVE_VERBOSITY = Verbosity.NORMAL


def set_verbosity(verbosity: Verbosity) -> None:
    """Set the process-wide verbosity used by default across the CLI."""
    global _ACTIVE_VERBOSITY  # noqa: PLW0603 - process-wide output verbosity
    _ACTIVE_VERBOSITY = verbosity


def get_verbosity() -> Verbosity:
    """Get the process-wide verbosity."""
    return _ACTIVE_VERBOSITY


@dataclass(frozen=True)
class UITheme:
    """Centralized styling tokens for terminal UX consistency.

    Nothing else in the CLI should hardcode a color, icon, or divider width.
    """

    # Colors
    accent: str = "cyan"
    success: str = "green"
    warning: str = "yellow"
    danger: str = "red"
    muted: str = "dim"
    cost: str = "magenta"
    panel_border: str = "bright_blue"
    table_key: str = "bright_cyan"
    table_value: str = "white"

    # Icons (single source so iconography is consistent across commands)
    icon_ok: str = "✓"
    icon_warn: str = "⚠"
    icon_err: str = "✗"
    icon_info: str = "ℹ"  # noqa: RUF001 - deliberate UI glyph
    icon_arrow: str = "→"
    icon_bullet: str = "•"

    # Layout
    rule_width: int = 72

    def color_for(self, level: str) -> str:
        """Return the theme color for a message *level* (accent as fallback)."""
        return {
            "success": self.success,
            "warning": self.warning,
            "error": self.danger,
            "info": self.accent,
        }.get(level, self.accent)

    def icon_for(self, level: str) -> str:
        """Return the theme icon for a message *level* (bullet as fallback)."""
        return {
            "success": self.icon_ok,
            "warning": self.icon_warn,
            "error": self.icon_err,
            "info": self.icon_info,
        }.get(level, self.icon_bullet)


def _as_rows(data: Rows) -> list[Row]:
    """Normalize a mapping or sequence of pairs into a list of string rows."""
    if isinstance(data, Mapping):
        return [(str(k), str(v)) for k, v in data.items()]
    return [(str(k), str(v)) for k, v in data]


class TerminalUI:
    """Reusable terminal UI renderer with a cohesive visual language.

    Builder methods (``key_values``, ``events_panel``) return Rich renderables.
    Flow methods (``header``, ``section``, ``status_item``, ``next_steps``,
    ``outputs``, ``runtime_config_error``, ``message``) print to the console.
    """

    def __init__(self, console_instance: Console, theme: UITheme | None = None):
        self.console = console_instance
        self.theme = theme or UITheme()

    # -- flow: structure ---------------------------------------------------

    def header(self, title: str) -> None:
        """Print a top-level command header as a bordered panel."""
        self.console.print()
        self.console.print(
            Panel.fit(
                f"[bold]{title}[/bold]",
                border_style=self.theme.panel_border,
                box=box.ROUNDED,
                padding=(0, 1),
            )
        )
        self.console.print()

    def section(self, title: str) -> None:
        """Print a subsection heading (replaces ad-hoc bold text + dividers)."""
        self.console.print()
        self.console.print(f"[bold]{title}[/bold]")

    def rule(self) -> None:
        """Print the one canonical horizontal divider."""
        self.console.print(
            f"[{self.theme.muted}]{'─' * self.theme.rule_width}[/{self.theme.muted}]"
        )

    # -- flow: messages ----------------------------------------------------

    def message(
        self,
        *,
        level: str,
        message: str,
        details: str | None = None,
        suggestions: list[str] | None = None,
        compact: bool = False,
    ) -> None:
        """Print a leveled message, compact inline or as a detailed panel.

        Parameters
        ----------
        level : str
            Message level (``success``, ``warning``, ``error``, ``info``);
            selects the color, icon, and label.
        message : str
            The primary message text.
        details : str | None
            Optional secondary line rendered in a muted style.
        suggestions : List[str] | None
            Optional list of follow-up suggestions.
        compact : bool
            When ``True`` and no details/suggestions are given, print a single
            inline line instead of a bordered panel.
        """
        color = self.theme.color_for(level)
        icon = self.theme.icon_for(level)
        label = {
            "error": "Error",
            "warning": "Warning",
            "success": "Success",
            "info": "Info",
        }.get(level, "Message")
        message = escape(message)
        details = escape(details) if details is not None else None
        suggestions = [escape(item) for item in suggestions] if suggestions else None

        if compact and not details and not suggestions:
            self.console.print(f"[{color}]{icon}[/{color}] {message}")
            return

        content = f"[{color}]{icon}[/{color}] [bold]{label}:[/bold] {message}"
        if details:
            content += f"\n[{self.theme.muted}]{details}[/{self.theme.muted}]"
        if suggestions:
            content += "\n\n[bold]Suggestions:[/bold]"
            for suggestion in suggestions:
                content += f"\n  {self.theme.icon_bullet} {suggestion}"

        border_color = color if level != "info" else self.theme.panel_border
        self.console.print(
            Panel(
                content,
                border_style=border_color,
                box=box.ROUNDED,
                padding=(0, 1),
                expand=False,
            )
        )

    def status_item(self, level: str, text: str, detail: str | None = None) -> None:
        """Print a single per-item status row (✓ / ⚠ / ✗ + text)."""
        color = self.theme.color_for(level)
        icon = self.theme.icon_for(level)
        text = escape(text)
        detail = escape(detail) if detail is not None else None
        line = f"  [{color}]{icon}[/{color}] {text}"
        if detail:
            line += f" [{self.theme.muted}]{detail}[/{self.theme.muted}]"
        self.console.print(line)

    def detail(self, text: str) -> None:
        """Print an indented, muted secondary line (sub-detail of an item)."""
        self.console.print(f"    [{self.theme.muted}]{escape(text)}[/{self.theme.muted}]")

    # -- builders: key/value data -----------------------------------------

    def key_values(
        self,
        data: Rows,
        *,
        title: str | None = None,
        as_panel: bool = False,
        border: str | None = None,
    ) -> RenderableType:
        """The one key/value renderer for config, metrics, and summaries.

        Parameters
        ----------
        data : Rows
            mapping or sequence of ``(key, value)`` pairs.
        title : str | None
            optional title (shown above the table, or as a panel title).
        as_panel : bool
            wrap the table in a bordered panel.
        border : str | None
            panel border color (defaults to the theme accent).
        """
        table = Table(
            title=None if as_panel else title,
            show_header=False,
            box=None,
            padding=(0, 2),
        )
        table.add_column("Key", style=self.theme.table_key, no_wrap=True)
        table.add_column("Value", style=self.theme.table_value)
        for key, value in _as_rows(data):
            table.add_row(key, value)

        if as_panel:
            return Panel(
                table,
                title=title,
                border_style=border or self.theme.accent,
                box=box.ROUNDED,
            )
        return table

    def events_panel(self, events: Iterable[str], title: str = "Recent Events") -> Panel:
        """Build a bordered panel listing recent event strings."""
        event_table = Table(show_header=False, box=None, padding=(0, 1))
        event_table.add_column(title, style=self.theme.muted)
        for event in events:
            event_table.add_row(escape(event))
        return Panel(
            event_table,
            title=title,
            border_style=self.theme.panel_border,
            box=box.ROUNDED,
        )

    # -- flow: outcome & follow-up ----------------------------------------

    def outputs(self, mapping: Rows, title: str = "Output") -> None:
        """Print the canonical 'what was produced and where' block."""
        self.console.print()
        self.console.print(
            f"[{self.theme.success}]{self.theme.icon_ok}[/{self.theme.success}] "
            f"[bold]{title}[/bold]"
        )
        for label, location in _as_rows(mapping):
            self.console.print(
                f"  [{self.theme.table_key}]{label}[/{self.theme.table_key}]: "
                f"[{self.theme.muted}]{location}[/{self.theme.muted}]"
            )

    def next_steps(self, steps: Sequence[str], title: str = "Next Steps") -> None:
        """Print the shared follow-up hint block.

        Steps are soft-wrapped so long, copy-pasteable command hints stay on a
        single line instead of being hard-wrapped mid-command.
        """
        if not steps:
            return
        self.console.print()
        self.console.print(f"[bold]{title}[/bold]")
        for idx, step in enumerate(steps, start=1):
            self.console.print(
                f"  [{self.theme.accent}]{idx}.[/{self.theme.accent}] {step}",
                soft_wrap=True,
            )

    def runtime_config_error(self, exc: Exception, warnings: Sequence[str] | None = None) -> None:
        """Print the standardized runtime-config resolution failure block."""
        self.message(
            level="error",
            message="Runtime config resolution failed",
            details=str(exc),
        )
        for warning in warnings or []:
            self.message(level="warning", message=str(warning), compact=True)


# Module-level renderer and thin functional wrappers ----------------------

ui = TerminalUI(console)


def print_header(title: str) -> None:
    """Print a top-level command header (module-level wrapper)."""
    ui.header(title)


def section(title: str) -> None:
    """Print a subsection heading (module-level wrapper)."""
    ui.section(title)


def rule() -> None:
    """Print the canonical horizontal divider (module-level wrapper)."""
    ui.rule()


def print_error(
    message: str, details: str | None = None, suggestions: list[str] | None = None
) -> None:
    """Print an error message with optional details and suggestions."""
    ui.message(level="error", message=message, details=details, suggestions=suggestions)


def print_warning(message: str, details: str | None = None) -> None:
    """Print a warning message with optional details."""
    ui.message(level="warning", message=message, details=details)


def print_success(message: str) -> None:
    """Print a compact success message."""
    ui.message(level="success", message=message, compact=True)


def print_info(message: str) -> None:
    """Print a compact informational message."""
    ui.message(level="info", message=message, compact=True)


def status_item(level: str, text: str, detail: str | None = None) -> None:
    """Print a single per-item status row (module-level wrapper)."""
    ui.status_item(level, text, detail)


def key_values(
    data: Rows,
    *,
    title: str | None = None,
    as_panel: bool = False,
    border: str | None = None,
) -> RenderableType:
    """Render key/value rows as a table or panel (module-level wrapper)."""
    return ui.key_values(data, title=title, as_panel=as_panel, border=border)


def events_panel(events: Iterable[str], title: str = "Recent Events") -> Panel:
    """Build a panel listing recent event strings (module-level wrapper)."""
    return ui.events_panel(events, title=title)


def print_outputs(mapping: Rows, title: str = "Output") -> None:
    """Print a mapping of output labels to paths (module-level wrapper)."""
    ui.outputs(mapping, title=title)


def print_next_steps(steps: Sequence[str], title: str = "Next Steps") -> None:
    """Print a list of suggested next steps (module-level wrapper)."""
    ui.next_steps(steps, title=title)


def print_runtime_config_error(exc: Exception, warnings: Sequence[str] | None = None) -> None:
    """Print a runtime-config error with optional warnings (wrapper)."""
    ui.runtime_config_error(exc, warnings)


class ExtractionProgress(Progress):
    """Overall extraction bar with a live row per document in flight.

    ``documents`` is a second, never-started Progress holding one task per
    running document; its rows render under the bar, each with its own timer.
    """

    def __init__(self, *columns, documents: Progress, **kwargs):
        # Set first: Progress.__init__ already renders once.
        self.documents = documents
        super().__init__(*columns, **kwargs)

    def get_renderables(self) -> Iterable[RenderableType]:
        """Render the overall bar, then the running documents."""
        yield from super().get_renderables()
        yield from self.documents.get_renderables()


def create_extraction_progress(console_instance: Console = console) -> ExtractionProgress:
    """Create the extraction display: an overall bar plus a row per running document.

    Add a row with ``progress.documents.add_task(name)`` when a document
    starts and remove it when the document finishes; names render as markup,
    so escape them. Long names are cut with an ellipsis, never the timers.
    The display is transient: lines printed above it are the lasting record.
    """
    documents = Progress(
        TextColumn(" "),
        TimeElapsedColumn(),
        TextColumn(
            "{task.description}",
            table_column=Column(ratio=1, no_wrap=True, overflow="ellipsis"),
        ),
        console=console_instance,
        expand=True,
    )
    return ExtractionProgress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}"),
        BarColumn(bar_width=20),
        TaskProgressColumn(),
        MofNCompleteColumn(),
        TextColumn(ui.theme.icon_bullet),
        TimeElapsedColumn(),
        TextColumn(ui.theme.icon_bullet),
        TimeRemainingColumn(),
        documents=documents,
        console=console_instance,
        transient=True,
    )


def display_json(data: dict, title: str | None = None) -> None:
    """Display JSON data with syntax highlighting."""
    import json

    json_str = json.dumps(data, indent=2)
    syntax = Syntax(json_str, "json", theme="monokai", line_numbers=False)
    if title:
        console.print(Panel(syntax, title=title, border_style=ui.theme.panel_border))
    else:
        console.print(syntax)


def display_yaml(data: dict, title: str | None = None) -> None:
    """Display YAML data with syntax highlighting."""
    import yaml

    yaml_str = yaml.dump(data, default_flow_style=False)
    syntax = Syntax(yaml_str, "yaml", theme="monokai", line_numbers=False)
    if title:
        console.print(Panel(syntax, title=title, border_style=ui.theme.panel_border))
    else:
        console.print(syntax)


def with_status(message: str, *, quiet: bool = False, spinner: str = "dots"):
    """Context manager: show a spinner unless quiet.

    Examples
    --------
    .. code-block:: python

        with with_status("Loading schema...", quiet=view.is_quiet):
            data = load_schema(path)
    """
    from contextlib import nullcontext

    if quiet:
        return nullcontext()
    return console.status(f"[{ui.theme.accent}]{message}[/{ui.theme.accent}]", spinner=spinner)


def ask_choice(prompt: str, choices: list[str], default: str | None = None) -> str:
    """Ask the user to select from a list of choices."""
    return Prompt.ask(prompt, choices=choices, default=default)


def ask_confirm(prompt: str, default: bool = False) -> bool:
    """Ask the user for yes/no confirmation."""
    return Confirm.ask(prompt, default=default)


def ask_text(prompt: str, default: str | None = None) -> str:
    """Ask the user for free-text input."""
    return Prompt.ask(prompt, default=default)


def create_file_tree(root_path: Path, title: str | None = None) -> Tree:
    """Create a visual tree representation of a directory."""
    tree = Tree(f"📁 [bold]{title or root_path.name}[/bold]", guide_style="dim")

    def add_items(
        parent_tree: Tree,
        path: Path,
        max_depth: int = 2,
        current_depth: int = 0,
    ) -> None:
        if current_depth >= max_depth:
            return
        try:
            items = sorted(path.iterdir(), key=lambda x: (not x.is_dir(), x.name))
            for item in items[:20]:
                if item.name.startswith("."):
                    continue
                if item.is_dir():
                    branch = parent_tree.add(f"📁 [bold]{item.name}[/bold]")
                    add_items(branch, item, max_depth, current_depth + 1)
                else:
                    parent_tree.add(f"📄 {item.name}")
        except PermissionError:
            parent_tree.add("[dim]Permission denied[/dim]")

    add_items(tree, root_path)
    return tree


def print_cost_estimate(
    total_docs: int,
    estimated_tokens: int,
    estimated_cost: str,
    estimated_time: float,
    model: str = DEFAULT_MODEL,
) -> None:
    """Print a formatted cost estimation panel."""
    rows = [
        ("Total documents", str(total_docs)),
        ("Estimated tokens", f"~{estimated_tokens:,}"),
        ("Model", model),
        ("Estimated cost", f"[{ui.theme.cost}]{estimated_cost}[/{ui.theme.cost}]"),
        ("Processing time", f"~{estimated_time:.1f} min"),
    ]
    console.print()
    console.print(
        ui.key_values(rows, title="Cost Estimation", as_panel=True, border=ui.theme.accent)
    )
    console.print()
