"""Pure source-quote normalization shared by discovery, extraction and validation."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from collections.abc import Iterable
from typing import Any

_PUNCTUATION = re.compile(r"[^\w\s]|_")
_LINE_HYPHEN = re.compile(r"([^\W\d_])[-‐‑]\s*\n\s*(?=[^\W\d_])")  # noqa: RUF001 - PDF hyphens
_ELLIPSIS = re.compile(r"…|\.{3}")
# Margin line and page numbers of testimony, transcripts and bills: runs of lines holding
# one integer, captured with the nearest word character on each side.
_MARGIN_NUMBERS = re.compile(r"(\w[^\w\n]*\n)(?:[^\S\n]*\d{1,4}[^\S\n]*\n)+(?=[^\w\n]*(\w))")
# Bump when matching rules change; stored grounding rejections from another version are retried.
MATCHER_VERSION = "2"


def _without_margin_numbers(text: str) -> str:
    """Drop margin-number runs between letters; next to a numeral they may be data."""
    return _MARGIN_NUMBERS.sub(
        lambda match: match[1] if match[1][0].isalpha() and match[2].isalpha() else match[0],
        text,
    )


def normalize(text: Any) -> str:
    """NFKD, remove marks/soft hyphens, join line hyphenation, normalize punctuation."""
    text = _LINE_HYPHEN.sub(r"\1", str(text).replace("­", ""))
    text = unicodedata.normalize("NFKD", text)
    if not text.isascii():
        text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(_PUNCTUATION.sub(" ", text.casefold()).split())


@lru_cache(maxsize=8)
def _haystacks(source_text: str) -> frozenset[str]:
    bases = {source_text, _without_margin_numbers(source_text)}
    variants = bases | {_LINE_HYPHEN.sub(r"\1 ", base) for base in bases}
    return frozenset(f" {normalize(text)} " for text in variants)


def _in_order(parts: list[str], haystack: str) -> bool:
    start = 0
    for part in parts:
        start = haystack.find(f" {part} ", start)
        if start < 0:
            return False
        start += len(part) + 1
    return True


def quote_present(quote: Any, source_text: str, *, elide: bool = True) -> bool:
    """Match on normalized word boundaries; ellipsis fragments must occur in order.

    A quote may skip margin line or page numbers (lines holding only an integer) between
    words; a number line next to a numeral is never skipped.
    With ``elide=False`` an ellipsis is literal punctuation (e.g. table-of-contents
    dot leaders), so the whole quote must occur contiguously.
    """
    if quote is None:
        return False
    fragments = _ELLIPSIS.split(str(quote)) if elide else [str(quote)]
    parts = [part for part in map(normalize, fragments) if part]
    return bool(parts) and any(_in_order(parts, haystack) for haystack in _haystacks(source_text))


def quote_in_segments(quote: Any, segments: Iterable[str], *, elide: bool = True) -> bool:
    """Match within one real sampled segment; never bridge disconnected windows."""
    return any(quote_present(quote, segment, elide=elide) for segment in segments)
