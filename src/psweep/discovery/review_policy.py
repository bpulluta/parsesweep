"""Pure review-policy checks and target binding shared by every runtime entry point."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from .targets import TARGET_INPUT_FIELDS, render_target_template


def normalize_newest_coverage(value: object) -> list[str] | None:
    """Narrow dynamically loaded freshness labels before policy validation."""
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(label, str) for label in value):
        raise ValueError("newest_coverage must list distinct labels defined in coverage")
    return value


def validate_review_policy(
    context_fields: list[str] | None,
    coverage: dict[str, str] | None,
    *,
    prefer_newest: object = False,
    newest_coverage: object = None,
) -> None:
    """Check metadata hints, coverage labels and selection mode before provider setup."""
    if type(prefer_newest) is not bool:
        raise ValueError("prefer_newest must be a boolean")
    if prefer_newest and coverage:
        raise ValueError("prefer_newest cannot be combined with coverage")
    context_fields = [] if context_fields is None else context_fields
    if (
        not isinstance(context_fields, list)
        or any(not isinstance(field, str) or not field for field in context_fields)
        or len(set(context_fields)) != len(context_fields)
    ):
        raise ValueError("context_fields must be distinct metadata field names")
    if set(context_fields) & TARGET_INPUT_FIELDS:
        raise ValueError("context_fields cannot include search input fields")
    if coverage is not None and (
        not isinstance(coverage, dict)
        or any(
            not isinstance(label, str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", label)
            or not isinstance(description, str)
            or not description.strip()
            for label, description in coverage.items()
        )
    ):
        raise ValueError("coverage must map simple labels to nonempty descriptions")
    newest_labels = normalize_newest_coverage(newest_coverage)
    if newest_labels is not None and (
        not newest_labels
        or len(set(newest_labels)) != len(newest_labels)
        or coverage is None
        or any(label not in coverage for label in newest_labels)
    ):
        raise ValueError("newest_coverage must list distinct labels defined in coverage")


def render_review_scope(
    description: str, coverage: dict[str, str] | None, target: Mapping[str, Any]
) -> tuple[str, dict[str, str]]:
    """Render domain-authored review requirements against one untrusted target row."""
    return render_target_template(description, target), {
        label: render_target_template(template, target)
        for label, template in (coverage or {}).items()
    }


def iter_review_scopes(
    description: str,
    context_fields: list[str] | None,
    coverage: dict[str, str] | None,
    targets: Iterable[Mapping[str, Any]],
    *,
    additional_templates: Iterable[str] = (),
) -> Iterator[tuple[str, dict[str, str]]]:
    """Validate all bindings before callers act on them, without materializing target rows."""
    validate_review_policy(context_fields, coverage)
    known_fields = set()
    additional_templates = tuple(additional_templates)
    for index, target in enumerate(targets):
        known_fields.update(target)
        try:
            scope = render_review_scope(description, coverage, target)
            for template in additional_templates:
                render_target_template(template, target)
        except ValueError as exc:
            raise ValueError(f"discovery.targets[{index}]: {exc}") from exc
        yield scope
    unknown = set(context_fields or []) - known_fields
    if unknown:
        raise ValueError(f"Unknown review context_fields: {sorted(unknown)}")
