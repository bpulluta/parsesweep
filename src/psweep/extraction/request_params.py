"""Validate authored generation options against the pinned SDK and provider route."""

import json
from collections.abc import Mapping
from difflib import get_close_matches
from functools import cache
from typing import Any, get_type_hints

from openai.types.chat.completion_create_params import CompletionCreateParamsBase
from pydantic import TypeAdapter, ValidationError

RUNTIME_OWNED = frozenset(
    # Request contract
    "model messages response_format max_tokens max_completion_tokens n stream_options tools "
    "tool_choice functions function_call parallel_tool_calls "
    # Output shape and external capabilities
    "audio modalities prediction logprobs top_logprobs web_search_options "
    # Retention, identity and unclassified semantics
    "store metadata prompt_cache_retention prompt_cache_options user safety_identifier moderation".split()
)


@cache
def _hints():
    return get_type_hints(CompletionCreateParamsBase)


@cache
def tunable_names() -> frozenset[str]:
    """Return SDK-typed generation options not reserved by ParseSweep."""
    return frozenset(_hints()) - RUNTIME_OWNED


@cache
def _adapter(name: str) -> TypeAdapter:
    return TypeAdapter(_hints()[name])


def check_static(alias: str, params: Mapping[str, Any]) -> None:
    """Reject unsupported names and incorrectly typed YAML before resolving routes."""
    for name, value in params.items():
        path = f"models.{alias}.params.{name}"
        if name in RUNTIME_OWNED or name == "extra_body":
            raise ValueError(f"{path}: owned by the runtime")
        if name not in tunable_names():
            close = get_close_matches(str(name), sorted(tunable_names()), n=1)
            hint = f" (did you mean '{close[0]}'?)" if close else ""
            raise ValueError(f"{path}: unknown request param{hint}")
        try:
            _adapter(name).validate_python(value, strict=True)
        except ValidationError:
            raise ValueError(f"{path}: invalid value for SDK request param") from None


def canonical(params: Mapping[str, Any]) -> str:
    """Stable serialization shared by validation and request identities."""
    return json.dumps(params, sort_keys=True, separators=(",", ":"), allow_nan=False)
