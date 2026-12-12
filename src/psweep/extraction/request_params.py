"""Validate authored generation options against the pinned SDK and provider route."""

import json
from collections.abc import Mapping
from difflib import get_close_matches
from functools import cache
from typing import Any, get_type_hints

from openai.types.chat.completion_create_params import CompletionCreateParamsBase
from pydantic import TypeAdapter, ValidationError

RUNTIME_OWNED = frozenset(
    {
        # Request contract
        "model",
        "messages",
        "response_format",
        "max_tokens",
        "max_completion_tokens",
        "n",
        "stream_options",
        "tools",
        "tool_choice",
        "functions",
        "function_call",
        "parallel_tool_calls",
        # Output shape and external capabilities
        "audio",
        "modalities",
        "prediction",
        "logprobs",
        "top_logprobs",
        "web_search_options",
        # Retention, identity and unclassified semantics
        "store",
        "metadata",
        "prompt_cache_retention",
        "prompt_cache_options",
        "user",
        "safety_identifier",
        "moderation",
    }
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


@cache
def _check_route(model: str, provider: str, encoded: str) -> None:
    import litellm
    from litellm.utils import get_optional_params

    params = json.loads(encoded)
    supported = litellm.get_supported_openai_params(model=model, custom_llm_provider=provider)
    unsupported = params.keys() - set(supported or ())
    if unsupported:
        raise ValueError(
            f"{provider} route {model}: unsupported params: {', '.join(sorted(unsupported))}"
        )
    try:
        get_optional_params(model=model, custom_llm_provider=provider, drop_params=False, **params)
    except (litellm.UnsupportedParamsError, ValueError):
        # Provider exceptions can contain request data; report only route and names.
        raise ValueError(
            f"{provider} route {model}: invalid combination of params: {', '.join(sorted(params))}"
        ) from None


def check_route(model: str, provider: str, params: Mapping[str, Any], *, proxy: bool) -> None:
    """Check individual names and their composition once per effective request profile."""
    from .llm_client import litellm_provider, litellm_route

    _check_route(
        litellm_route(model, provider, proxy=proxy),
        litellm_provider(model, provider, proxy=proxy),
        canonical(params),
    )
