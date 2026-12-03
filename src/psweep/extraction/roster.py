"""Roster-anchored candidate matching (the single target matcher) and quote verification."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import combinations, pairwise
from typing import Any

from psweep.config import RuntimeConfigError
from psweep.discovery.targets import identify_target, iter_targets, target_identity
from psweep.extraction.section_locator import split_text_sections
from psweep.utils.normalizers import US_STATES
from psweep.utils.evidence import normalize, quote_present

WINDOW_CHARS = 2_000
WINDOW_CONTEXT_CHARS = 400
_ADDRESS_STATE = re.compile(r",\s*([A-Z]{2})\b|\b([A-Z]{2})\s+\d{5}(?:-\d{4})?\b")
# A row cell whose label names a state ("State: CA", "state_abbr: CA").
_LABELLED_STATE = re.compile(
    r"(?:^|\|)[^|:\n]*?(?<![A-Za-z])(?i:state)(?![A-Za-z])[^|:\n]*:[ \t]*([A-Z]{2})[ \t]*(?=\||$)",
    re.MULTILINE,
)
_STATE_CODES = frozenset(US_STATES.values())
_ROW_CELL = " | "
logger = logging.getLogger(__name__)


def _ngram_index(names: Iterable[tuple[str, Any]]) -> dict[tuple[str, ...], list]:
    index: dict[tuple[str, ...], list] = {}
    for name, value in names:
        tokens = tuple(normalize(name).split())
        if tokens:
            index.setdefault(tokens, []).append(value)
    return index


def _lookup(tokens: Sequence[str], index: dict, longest: int, heads: set[str]):
    for start, token in enumerate(tokens):
        if token not in heads:
            continue
        for size in range(1, min(longest, len(tokens) - start) + 1):
            yield from index.get(tuple(tokens[start : start + size]), ())


_STATE_NAMES = _ngram_index((name, code) for name, code in US_STATES.items() if len(name) > 2)
_STATE_LONGEST = max(map(len, _STATE_NAMES))
_STATE_HEADS = {tokens[0] for tokens in _STATE_NAMES}


def _state_code(value: Any) -> str | None:
    return US_STATES.get(str(value or "").strip().lower())


def _tokens(text: Any) -> tuple[str, ...]:
    return tuple(normalize(text).split())


def _alias_index(
    names: dict[tuple[str, ...], list[str]],
    own_names: dict[str, tuple[str, ...]],
    aliases: dict[str, list[str]],
    states: dict[str, frozenset[str]],
) -> dict[tuple[str, ...], tuple[str, ...]]:
    """Map alias tokens to their owners, dropping any alias that another target
    in an overlapping state also claims as an alias or canonical name.
    """
    owners: dict[tuple[str, ...], list[str]] = {}
    for target_id, values in aliases.items():
        for tokens in dict.fromkeys(map(_tokens, values)):
            if tokens != own_names[target_id]:
                owners.setdefault(tokens, []).append(target_id)
    index, dropped = {}, []
    for tokens, ids in owners.items():
        rivals = [*ids, *(other for other in names.get(tokens, ()) if other not in ids)]
        if any(
            states[first] & states[second]
            for first, second in combinations(rivals, 2)
            if first in ids
        ):
            dropped.append(" ".join(tokens))
        else:
            index[tokens] = tuple(sorted(ids))
    if dropped:
        logger.warning(
            "Dropped %d roster aliases claimed by more than one target in a state "
            "(they match nothing): %s",
            len(dropped),
            ", ".join(dropped[:5]),
        )
    return index


@dataclass(frozen=True)
class Roster:
    """Target identities indexed by n-grams of their name field.

    ``aliases`` maps exact alias tokens to their owners and is kept apart from
    ``index``: aliases match only through :func:`scan_alias_windows`.
    """

    fields: tuple[str, ...]
    targets: dict[str, dict[str, Any]]
    index: dict[tuple[str, ...], list[str]]
    longest: int
    heads: frozenset[str]
    ambiguous: dict[str, frozenset[str]]
    aliases: dict[tuple[str, ...], tuple[str, ...]]
    alias_states: dict[str, frozenset[str]]

    @classmethod
    def build(cls, rows: Iterable[dict[str, Any]], fields: Sequence[str]) -> Roster:
        """Build a roster from target rows keyed by ``fields``."""
        targets, aliases = {}, {}
        for row in rows:
            identity = target_identity(row, fields)
            target_id = identify_target(row, fields)
            targets[target_id] = identity
            if row.get("aliases"):
                aliases[target_id] = row["aliases"]
        index = _ngram_index(
            (identity[fields[-1]], target_id) for target_id, identity in targets.items()
        )
        alias_states = {}
        if aliases:
            states = {
                target_id: frozenset(map(_state_code, map(identity.get, fields[:-1]))) - {None}
                for target_id, identity in targets.items()
            }
            missing = [targets[target_id] for target_id in aliases if not states[target_id]]
            if missing:
                message = (
                    f"Targets with aliases but no state-valued identity field: {missing[:5]}; "
                    "aliases need a state in discovery.partition_by"
                )
                raise RuntimeConfigError(message)
            own_names = {
                target_id: _tokens(targets[target_id][fields[-1]]) for target_id in aliases
            }
            aliases = _alias_index(index, own_names, aliases, states)
            alias_states = {
                target_id: states[target_id] for ids in aliases.values() for target_id in ids
            }
        ambiguous = {
            target_id: frozenset(_state_code(targets[target_id][field]) for field in fields[:-1])
            - {None}
            for target_ids in index.values()
            if len(target_ids) > 1
            for target_id in target_ids
        }
        return cls(
            fields=tuple(fields),
            targets=targets,
            index=index,
            longest=max(map(len, index), default=0),
            heads=frozenset(tokens[0] for tokens in index),
            ambiguous=ambiguous,
            aliases=aliases,
            alias_states=alias_states,
        )

    def key(self, item: dict[str, Any]) -> tuple:
        """Normalized roster identity of ``item``."""
        return tuple(normalize(item.get(field) or "") for field in self.fields)

    def _name_at(self, tokens: Sequence[str], start: int) -> int:
        if tokens[start] not in self.heads:
            return 0
        for size in range(min(self.longest, len(tokens) - start), 0, -1):
            if tuple(tokens[start : start + size]) in self.index:
                return size
        return 0

    def states(self, text: str) -> set[str]:
        """State evidence: full names outside roster-name spans, codes in
        addresses, in state-labelled cells, or alone on the line after a line
        that is exactly a roster name (card layouts).
        """
        found = {
            code
            for match in _ADDRESS_STATE.finditer(text)
            if (code := match.group(1) or match.group(2)) in _STATE_CODES
        }
        found.update(
            code
            for match in _LABELLED_STATE.finditer(text)
            if (code := match.group(1)) in _STATE_CODES
        )
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        found.update(
            line
            for previous, line in pairwise(lines)
            if line in _STATE_CODES and tuple(normalize(previous).split()) in self.index
        )
        tokens, segment, start = normalize(text).split(), [], 0
        while start < len(tokens):
            size = self._name_at(tokens, start)
            if size:
                found.update(_lookup(segment, _STATE_NAMES, _STATE_LONGEST, _STATE_HEADS))
                segment, start = [], start + size
            else:
                segment.append(tokens[start])
                start += 1
        found.update(_lookup(segment, _STATE_NAMES, _STATE_LONGEST, _STATE_HEADS))
        return found


def roster_fields(inputs: dict[str, Any], key_fields: Sequence[str]) -> tuple[str, ...] | None:
    """Roster mode is on iff targets exist and key_fields equal partition_by."""
    partition_by = inputs.get("partition_by") or []
    if not inputs.get("targets") or not partition_by:
        return None
    if set(key_fields) == set(partition_by):
        return tuple(partition_by)
    if set(key_fields) & set(partition_by):
        message = (
            "identity.deduplication.key_fields partially overlaps "
            f"discovery.partition_by ({sorted(key_fields)} vs {sorted(partition_by)}); "
            "make them equal for roster extraction or disjoint otherwise"
        )
        raise RuntimeConfigError(message)
    return None


def load_roster(inputs: dict[str, Any], metadata) -> Roster | None:
    """Load the discovery target roster when roster mode is derived."""
    fields = roster_fields(inputs, metadata.get_deduplication_key_fields())
    if fields is None:
        return None
    array = metadata.get_main_data_array()
    items = metadata.schema.get("properties", {}).get(array, {}).get("items", {})
    missing = [field for field in fields if field not in items.get("properties", {})]
    if missing:
        message = f"Roster identity fields must be top-level '{array}' item fields: {missing}"
        raise RuntimeConfigError(message)
    return Roster.build(iter_targets(inputs["targets"]), fields)


def _reach(lines: Sequence[str], number: int, step: int) -> int:
    """Farthest line from ``number`` within ``WINDOW_CONTEXT_CHARS`` of non-blank text.

    The nearest non-blank neighbour is always kept, so card layouts (name, then
    label/value lines) and long table rows both keep their context.
    """
    index, used = number, 0
    while 0 <= index + step < len(lines):
        size = len(lines[index + step].strip())
        if used and used + size > WINDOW_CONTEXT_CHARS:
            break
        index += step
        used += size
    return index


def _spans(text: str, roster: Roster):
    """Yield ``(span, [(hits, context), ...])``; each source line is in at most one span."""
    for chunk in split_text_sections(text):
        body = chunk.to_text()
        lines = body.splitlines()
        hits = [
            (number, ids)
            for number, line in enumerate(lines)
            if (
                ids := set(
                    _lookup(normalize(line).split(), roster.index, roster.longest, roster.heads)
                )
            )
        ]
        if not hits:
            continue
        if len(body) <= WINDOW_CHARS:
            yield body, [(ids, body) for _, ids in hits]
            continue
        group: list[tuple[set[str], str]] = []
        start = end = 0
        for number, ids in hits:
            low, high = _reach(lines, number, -1), _reach(lines, number, 1)
            if group and low > end + 1:
                yield "\n".join(lines[start : end + 1]), group
                group = []
            if not group:
                start = low
            end = high
            group.append((ids, "\n".join(lines[low : high + 1])))
        yield "\n".join(lines[start : end + 1]), group


def scan_candidates(text: str, roster: Roster) -> list[tuple[str, set[str]]]:
    """Return ordered unique spans with the state-disambiguated targets they hold."""
    context_states: dict[str, set[str]] = {}
    document_states: set[str] | None = None
    found: dict[str, set[str]] = {}
    for span, group in _spans(text, roster):
        kept: set[str] = set()
        for hits, context in group:
            unique = hits - roster.ambiguous.keys()
            kept |= unique
            if unique == hits:
                continue
            if context not in context_states:
                context_states[context] = roster.states(context)
            states = context_states[context]
            if not states:
                if document_states is None:
                    document_states = roster.states(text)
                states = document_states
            kept |= {
                target_id
                for target_id in hits - unique
                if not states
                or not roster.ambiguous[target_id]
                or roster.ambiguous[target_id] & states
            }
        if kept:
            found.setdefault(span, set()).update(kept)
    return list(found.items())


def _alias_states(line: str) -> set[str]:
    """Codes of the state-labelled cells of a row (any value, so a foreign one rejects)."""
    return {match.group(1) for match in _LABELLED_STATE.finditer(line)}


def _card_state(line: str) -> str | None:
    return line if line in _STATE_CODES else (_state_code(line) if len(line) > 2 else None)


def scan_alias_windows(text: str, roster: Roster) -> list[tuple[str, str, str]]:
    """Return ``(window, target_id, alias)`` alias hits in document order.

    Runs on the whole document, before sectioning. An alias hits a labelled row
    only through the row's first cell (``Label: <alias> | ... | State: AZ``) and
    a card only as a line that is exactly the alias followed by a line that is
    exactly a state; the state must be one of the owner's states, on that row or
    card. ``alias`` is the name as written in the source.
    """
    if not roster.aliases:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    found = []
    for number, line in enumerate(lines):
        first, _, rest = line.partition(_ROW_CELL)
        label, separator, value = first.partition(": ")
        if rest and separator and label:
            alias, window, states = value.strip(), line, _alias_states(line)
        elif number + 1 < len(lines) and (state := _card_state(lines[number + 1])):
            alias, window, states = line, None, {state}
        else:
            continue
        owners = roster.aliases.get(_tokens(alias))
        if not owners or not states:
            continue
        for target_id in owners:
            if states <= roster.alias_states[target_id]:
                if window is None:
                    window = "\n".join(lines[number : _reach(lines, number, 1) + 1])
                found.append((window, target_id, alias))
    return found


def _pieces(text: str, budget: int):
    """Split ``text`` at line boundaries into parts no longer than ``budget``."""
    while len(text) > budget:
        cut = text.rfind("\n", 0, budget)
        cut = cut if cut > 0 else budget
        yield text[:cut]
        text = text[cut:].lstrip("\n")
    yield text


def batch(candidates: list[tuple[str, set[str]]], budget: int) -> list[tuple[str, list[str]]]:
    """Group spans in document order so each call's text fits ``budget``."""
    batches: list[tuple[list[str], set[str]]] = []
    size = budget
    for span, target_ids in candidates:
        for piece in _pieces(span, budget):
            if size + len(piece) > budget:
                batches.append(([], set()))
                size = 0
            batches[-1][0].append(piece)
            batches[-1][1].update(target_ids)
            size += len(piece) + 2
    return [("\n\n".join(texts), sorted(ids)) for texts, ids in batches]


def batch_local(
    roster: Roster,
    spans: list[tuple[str, set[str]]],
    windows: list[tuple[str, str, str]],
    max_context: int,
    prefix_len: int,
) -> list[tuple[str, list[str]]]:
    """Group canonical spans, then alias windows, so each call fits ``max_context``.

    A batch carries only its own items' ids, and its text, its own candidate
    block and the ``prefix_len`` source-context prefix stay within
    ``max_context``. An oversized span is split at line boundaries and each
    piece keeps only the span ids whose name is on one of its lines.
    """
    hints, frame, lengths = _alias_hints(windows), len(candidates_block(roster, ())), {}

    def block_len(ids: Iterable[str]) -> int:
        for target_id in ids:
            if target_id not in lengths:
                lengths[target_id] = len(_candidate_line(roster, target_id, hints)) + 1
        return frame + sum(map(lengths.get, ids))

    items = [*spans, *((window, {target_id}) for window, target_id, _ in windows)]
    pieces = []
    for number, (text, ids) in enumerate(items):
        room = max_context - prefix_len - block_len(ids)
        if room <= 0:
            message = (
                f"roster candidates {sorted(ids)} alone exceed max_context ({max_context}); "
                "raise extraction.max_context"
            )
            raise ValueError(message)
        if len(text) <= room:
            pieces.append((text, set(ids)))
            continue
        for piece in _pieces(text, room):
            if number >= len(spans):
                pieces.append((piece, set(ids)))
            elif kept := ids & {
                target_id
                for line in piece.splitlines()
                for target_id in _lookup(
                    normalize(line).split(), roster.index, roster.longest, roster.heads
                )
            }:
                pieces.append((piece, kept))
    batches: list[tuple[list[str], set[str], int]] = []
    for piece, ids in pieces:
        if batches:
            texts, owned, size = batches[-1]
            merged = owned | ids
            if size + 2 + len(piece) + prefix_len + block_len(merged) <= max_context:
                batches[-1] = ([*texts, piece], merged, size + 2 + len(piece))
                continue
        batches.append(([piece], set(ids), len(piece)))
    return [("\n\n".join(texts), sorted(ids)) for texts, ids, _ in batches]


def candidate_hash(
    roster: Roster, target_ids: Iterable[str], alias_windows: Sequence[tuple[str, str, str]] = ()
) -> str:
    """Stable hash of the candidate identities and, when present, the alias hits."""
    identities = sorted(
        json.dumps(roster.targets[target_id], sort_keys=True, default=str)
        for target_id in set(target_ids)
    )
    payload: list = identities
    if alias_windows:
        hits = [
            [hashlib.sha256(window.encode()).hexdigest(), target_id, alias]
            for window, target_id, alias in alias_windows
        ]
        payload = [identities, hits]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def _alias_hints(alias_windows: Sequence[tuple[str, str, str]]) -> dict[str, str]:
    """Hint per target id admitted by an alias hit: the aliases as written."""
    aliases: dict[str, dict[str, None]] = {}
    for _, target_id, alias in alias_windows:
        aliases.setdefault(target_id, {})[alias] = None
    return {
        target_id: ", ".join(json.dumps(alias, ensure_ascii=True) for alias in names)
        for target_id, names in aliases.items()
    }


def _candidate_line(roster: Roster, target_id: str, hints: dict[str, str]) -> str:
    line = json.dumps(roster.targets[target_id], ensure_ascii=True, default=str)
    return f"{line} (listed in this source as {hints[target_id]})" if target_id in hints else line


def candidates_block(
    roster: Roster, target_ids: Iterable[str], alias_windows: Sequence[tuple[str, str, str]] = ()
) -> str:
    """Prompt block listing the candidate identities, with this document's alias hints."""
    hints = _alias_hints(alias_windows)
    lines = [
        "=== ROSTER CANDIDATES (added by ParseSweep; not part of the source document) ===",
        f"Emit items only for these identities, copying {', '.join(roster.fields)} verbatim:",
        *(_candidate_line(roster, target_id, hints) for target_id in target_ids),
        "=== END ROSTER CANDIDATES ===",
        "",
    ]
    return "\n".join(lines) + "\n"


def evidence_nodes(node: Any, path: Sequence[str], location: str = ""):
    """Yield ``(location, node)`` for every node reached by ``path`` (``*`` = each list item)."""
    if not path:
        yield location, node
    elif path[0] == "*":
        for index, child in enumerate(node if isinstance(node, list) else ()):
            yield from evidence_nodes(child, path[1:], f"{location}[{index}]")
    elif isinstance(node, dict) and path[0] in node:
        key = f"{location}.{path[0]}" if location else path[0]
        yield from evidence_nodes(node[path[0]], path[1:], key)


@dataclass(frozen=True)
class QuoteRows:
    """Rows mode: every compiled row carries its verbatim quote in ``field``.

    A row is an ``array`` item, or the item merged with each
    ``row_array`` child.
    """

    array: str
    row_array: str | None
    field: str


def _rejected(location: str, quote: Any) -> str:
    shown = json.dumps(quote[:160], ensure_ascii=False) if isinstance(quote, str) else "null"
    return f"unverified quote at {location}: {shown}"


def _drop_unquoted_rows(data: dict, rows: QuoteRows, source_text: str) -> list[str]:
    """Drop rows whose quote is absent, and items left without rows; one warning per row."""
    warnings, items = [], []
    for index, item in enumerate(data.get(rows.array) or []):
        location = f"{rows.array}[{index}]"
        children = item.get(rows.row_array) if rows.row_array else None
        if not children:
            quote = item.get(rows.field)
            if quote_present(quote, source_text):
                items.append(item)
            else:
                warnings.append(_rejected(f"{location}.{rows.field}", quote))
            continue
        kept = []
        for number, child in enumerate(children):
            quote = {**item, **child}.get(rows.field)
            if quote_present(quote, source_text):
                kept.append(child)
            else:
                where = f"{location}.{rows.row_array}[{number}].{rows.field}"
                warnings.append(_rejected(where, quote))
        if kept:
            items.append({**item, rows.row_array: kept})
    if rows.array in data:
        data[rows.array] = items
    return warnings


def verify_quotes(
    data: dict,
    source_text: str,
    *,
    evidence: Sequence[Sequence[str]] = (),
    rows: QuoteRows | None = None,
) -> list[str]:
    """Drop ``rows`` and null ``evidence`` whose quote is not in the source.

    The one quote check for roster and rows mode. Returns one warning
    per rejection.
    """
    warnings = _drop_unquoted_rows(data, rows, source_text) if rows else []
    for path in evidence:
        for location, node in evidence_nodes(data, path):
            if not isinstance(node, dict):
                continue
            quote = node.get("quote")
            if quote is None and node.get("value") is None:
                continue
            if quote_present(quote, source_text):
                continue
            node["value"] = node["quote"] = None
            warnings.append(_rejected(location, quote))
    return warnings
