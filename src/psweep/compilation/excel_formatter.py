#!/usr/bin/env python3
"""
Excel export with professional formatting.

Creates clean, readable Excel spreadsheets with proper styling.
"""

import json
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from psweep.utils.spreadsheet import literal_worksheet
from .roster import evidence_json

# Built-in defaults for column centering. These are the single source of truth
# for the centering heuristic; a domain can override either one via
# ``compilation.output.center_align_columns`` / ``center_align_max_length``
# (see SchemaMetadata). When neither is configured, behavior is unchanged.
DEFAULT_CENTER_ALIGN_MAX_LENGTH: float = 30.0
EXCEL_MAX_CELL_CHARACTERS = 32_767
ROSTER_EVIDENCE_HEADER = "psweep_roster_evidence_header"
DEFAULT_CENTER_ALIGN_COLUMN_NAMES: frozenset[str] = frozenset(
    {"state", "county", "city", "type", "value", "unit", "date", "number"}
)


def fits_excel(text):
    """Whether a string fits one Excel cell in UTF-16 code units."""
    limit = EXCEL_MAX_CELL_CHARACTERS
    return len(text) <= limit // 2 or (
        len(text) <= limit and len(text.encode("utf-16-le")) <= 2 * limit
    )


def representative_if_overflow(full):
    """Return the original representative envelope only for citation-induced overflow."""
    if not isinstance(full, str) or fits_excel(full):
        return None
    try:
        evidence = json.loads(full)
    except ValueError:
        evidence = None
    if isinstance(evidence, dict):
        removed = False
        for cell in evidence.values():
            if isinstance(cell, dict) and isinstance(cell.get("citations"), list):
                del cell["citations"]
                removed = True
        if removed:
            compact = evidence_json(evidence)
            if fits_excel(compact):
                return compact
    raise ValueError(
        f"Excel cells support at most {EXCEL_MAX_CELL_CHARACTERS:,} UTF-16 code units; "
        "select CSV to preserve evidence. No export was written."
    )


def _write_full_evidence(workbook, overflow):
    """Keep the workbook self-contained; comments locate verbatim, literal text chunks."""
    sheet = None
    next_row = 1
    chunk_size = EXCEL_MAX_CELL_CHARACTERS // 2  # safe even for non-BMP characters
    for (row, column), full in overflow.items():
        locations = []
        for offset in range(0, len(full), chunk_size):
            if sheet is None or next_row > 1_048_576:
                sheet = workbook.create_sheet("Full evidence")
                next_row = 1
            if offset == 0 or next_row == 1:
                locations.append(f"'{sheet.title}'!A{next_row}")
            cell = sheet.cell(next_row, 1, full[offset : offset + chunk_size])
            cell.data_type = "s"
            next_row += 1
            if next_row > 1_048_576 or offset + chunk_size >= len(full):
                locations[-1] += f":A{next_row - 1}"
        workbook["Data"].cell(row, column).comment = Comment(
            "Full evidence JSON (concatenate in order): " + ", ".join(locations), "ParseSweep"
        )


class ExcelFormatter:
    """
    Export DataFrame to professionally formatted Excel file.

    Features:

    - Dark blue header with white bold text
    - Alternating row colors (white/light gray) for readability
    - Text wrapping enabled for long content
    - Centered alignment for short fields, left-aligned for details
    - Auto-adjusted column widths with smart limits
    - Frozen header row for scrolling
    - Clean borders throughout
    """

    @staticmethod
    def _sanitize_for_excel(value):
        """Remove Excel-illegal characters from cell values."""
        if not isinstance(value, str):
            return value
        # Remove control characters (U+0000 to U+001F, except tab/newline/cr)
        # Excel doesn't allow most control characters
        return "".join(ch if ord(ch) >= 32 or ch in "\t\n\r" else "" for ch in value)

    def save(
        self,
        df: pd.DataFrame,
        output_path: Path,
        freeze_columns: int = 0,
        auto_width: bool = True,
        center_align_columns: list[str] | None = None,
        center_align_max_length: float | None = None,
    ):
        """
        Save DataFrame to professionally formatted Excel file.

        Parameters
        ----------
        df : pd.DataFrame
            DataFrame to export
        output_path : Path
            Path for output Excel file
        freeze_columns : int
            Number of leading columns to freeze
        auto_width : bool
            Whether to auto-size columns
        center_align_columns : list[str], optional
            Column names (matched case-insensitively) that should always be
            center-aligned regardless of content length. Defaults to
            :data:`DEFAULT_CENTER_ALIGN_COLUMN_NAMES` when ``None``.
        center_align_max_length : float, optional
            Columns whose sampled average value length is below this threshold
            are center-aligned. Defaults to
            :data:`DEFAULT_CENTER_ALIGN_MAX_LENGTH` when ``None``.

        Examples
        --------
        >>> formatter = ExcelFormatter()
        >>> formatter.save(df, Path("output.xlsx"))
        """
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Sanitize all string values to remove Excel-illegal characters
        df_clean = df.copy()
        overflow = {}
        evidence_column = df.attrs.get(ROSTER_EVIDENCE_HEADER)
        if evidence_column is not None and evidence_column in df.columns:
            column = df.columns.get_loc(evidence_column)
            for row, full in enumerate(df[evidence_column]):
                compact = representative_if_overflow(full)
                if compact is not None:
                    df_clean.iloc[row, column] = compact
                    overflow[row + 2, column + 1] = full
        for col in df_clean.columns:
            df_clean[col] = df_clean[col].apply(self._sanitize_for_excel)

        # Write data
        with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
            df_clean.to_excel(writer, sheet_name="Data", index=False)
            literal_worksheet(writer.sheets["Data"])

        # Load workbook for styling
        wb = load_workbook(output_path)
        ws = wb["Data"]

        # Apply all formatting
        self._apply_header_style(ws)
        center_aligned_cols = self._identify_center_aligned_columns(
            df,
            center_align_columns=center_align_columns,
            center_align_max_length=center_align_max_length,
        )
        self._apply_data_row_styles(ws, center_aligned_cols)
        if auto_width:
            self._apply_column_widths(ws, center_aligned_cols)
        self._freeze_header(ws, freeze_columns)
        _write_full_evidence(wb, overflow)

        # Save
        wb.save(output_path)

    def _apply_header_style(self, ws):
        """Apply dark blue header with white bold text."""
        header_fill = PatternFill(
            start_color="FF1F4E78",  # Dark blue
            end_color="FF1F4E78",
            fill_type="solid",
        )
        header_font = Font(bold=True, color="FFFFFFFF", size=11)
        thin_border = self._get_thin_border()

        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.border = thin_border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    def _identify_center_aligned_columns(
        self,
        df: pd.DataFrame,
        center_align_columns: list[str] | None = None,
        center_align_max_length: float | None = None,
    ) -> list:
        """
        Identify columns that should be center-aligned.

        Short/categorical columns get centered, long text gets
        left-aligned. A column is centered when its sampled average length
        is below ``center_align_max_length`` OR its name is listed in
        ``center_align_columns`` (case-insensitive). Both fall back to the
        module defaults when ``None``, preserving the built-in heuristic.

        Parameters
        ----------
        df : pd.DataFrame
            Source DataFrame
        center_align_columns : list[str], optional
            Column names to always center; defaults to
            :data:`DEFAULT_CENTER_ALIGN_COLUMN_NAMES`.
        center_align_max_length : float, optional
            Average-length threshold; defaults to
            :data:`DEFAULT_CENTER_ALIGN_MAX_LENGTH`.

        Returns
        -------
        list
            List of column letters that should be centered
        """
        max_length_threshold = (
            center_align_max_length
            if center_align_max_length is not None
            else DEFAULT_CENTER_ALIGN_MAX_LENGTH
        )
        forced_names = (
            {name.lower() for name in center_align_columns}
            if center_align_columns is not None
            else DEFAULT_CENTER_ALIGN_COLUMN_NAMES
        )

        center_aligned_cols = []

        for idx, col_name in enumerate(df.columns, start=1):
            col_letter = get_column_letter(idx)
            sample_values = df[col_name].dropna().astype(str).head(20)
            avg_length = sample_values.str.len().mean() if len(sample_values) > 0 else 0

            # Center if: numeric-like, dates, short categorical values
            is_short = avg_length < max_length_threshold
            is_named = str(col_name).lower() in forced_names
            if is_short or is_named:
                center_aligned_cols.append(col_letter)

        return center_aligned_cols

    def _apply_data_row_styles(self, ws, center_aligned_cols: list):
        """
        Apply alternating row colors and cell formatting.

        Parameters
        ----------
        ws
            Worksheet object
        center_aligned_cols : list
            List of column letters to center-align
        """
        # Define fills
        white_fill = PatternFill(start_color="FFFFFFFF", end_color="FFFFFFFF", fill_type="solid")
        gray_fill = PatternFill(
            start_color="FFF2F2F2",  # Light gray
            end_color="FFF2F2F2",
            fill_type="solid",
        )

        data_font = Font(size=10)
        thin_border = self._get_thin_border()

        # Style data rows with alternating colors
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, max_row=ws.max_row), start=2):
            # Alternate row color
            row_fill = white_fill if row_idx % 2 == 0 else gray_fill

            for cell in row:
                cell.fill = row_fill
                cell.border = thin_border
                cell.font = data_font

                # Smart alignment based on column
                col_letter = get_column_letter(cell.column)
                if col_letter in center_aligned_cols:
                    cell.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

    def _apply_column_widths(self, ws, center_aligned_cols: list):
        """
        Auto-adjust column widths with smart sizing.

        Parameters
        ----------
        ws
            Worksheet object
        center_aligned_cols : list
            List of column letters that are centered
        """
        for column in ws.columns:
            max_length = 0
            column_letter = get_column_letter(column[0].column)

            for cell in column:
                try:
                    cell_value = str(cell.value) if cell.value is not None else ""
                    max_length = max(max_length, len(cell_value))
                except Exception:  # noqa: BLE001, S110 - column width is cosmetic; any cell error is non-fatal
                    pass

            # Set width with reasonable limits
            # Narrower for short columns, wider for details
            if column_letter in center_aligned_cols:
                adjusted_width = min(max(max_length + 2, 12), 25)  # Centered cols: 12-25
            else:
                adjusted_width = min(max(max_length + 2, 20), 60)  # Text cols: 20-60

            ws.column_dimensions[column_letter].width = adjusted_width

        # Set default row height to accommodate wrapped text
        for row in range(2, ws.max_row + 1):
            ws.row_dimensions[row].height = None  # Auto-height

    def _freeze_header(self, ws, freeze_columns: int = 0):
        """Freeze the header row and an optional number of leading columns."""
        freeze_columns = max(freeze_columns, 0)
        freeze_column_letter = get_column_letter(freeze_columns + 1)
        ws.freeze_panes = f"{freeze_column_letter}2"

    def _get_thin_border(self) -> Border:
        """Get standard thin border style."""
        return Border(
            left=Side(style="thin", color="D3D3D3"),
            right=Side(style="thin", color="D3D3D3"),
            top=Side(style="thin", color="D3D3D3"),
            bottom=Side(style="thin", color="D3D3D3"),
        )
