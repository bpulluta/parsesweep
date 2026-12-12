"""Resolve model names, providers, and credentials for every LLM stage.

Extraction, discovery review, page targeting, and validation share this
boundary. Stage values can be literal model names or aliases
from the top-level ``models`` map. Alias names are user-chosen.

Model precedence is stage value (alias or literal), explicit caller
fallback, environment-configured model, then ``DEFAULT_MODEL``.

An explicit supported provider wins over name-based detection. ``None``
and ``"auto"`` retain configured/heuristic resolution, including custom
Azure deployment names. Credentials come from the configured provider
when it matches, otherwise only from the target's ambient environment.
A missing target key remains ``None``, never another provider's key.

A configured ``base_url`` routes all models through that proxy with its
configured key, regardless of provider override or model name.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urlsplit

from .request_params import canonical, check_route

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_LLM_TIMEOUT_SECONDS = 600
# Fallback models when the environment names none (src/psweep/utils/config.py).
DEFAULT_PROVIDER_MODELS: dict[str, str] = {
    "anthropic": "claude-haiku-5-5",
    "gemini": "gemini-3.1-flash-lite",
}

# Single source for the character limit shared by CLI/API extraction,
# multi-model validation, and DocumentExtractor. See the defaults tests.
DEFAULT_MAX_CONTEXT = 600000
DEFAULT_MAX_CONCURRENT = 4

# Canonical runtime providers, covering every detect_provider result.
# "auto" requests resolution rather than naming a runtime provider.
KNOWN_PROVIDERS: frozenset[str] = frozenset(
    {"openai", "azure", "anthropic", "gemini", "meta", "mistral"}
)

# Target provider's ambient key, used only across providers. Meta/Llama
# has no canonical host/key; use configured credentials or a proxy.
_PROVIDER_ENV_KEY: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "azure": "AZURE_OPENAI_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}


def _get_llm_config(llm_config: dict[str, Any] | None) -> dict[str, Any]:
    """Return the given llm_config or lazily load the global one."""
    if llm_config is not None:
        return llm_config
    # Config imports this factory when selecting its OpenAI default.
    from psweep.utils.config import get_config

    return get_config().llm_config or {}


def resolve_model_spec(
    stage_value: str | None,
    *,
    models: dict[str, Any] | None = None,
    llm_config: dict[str, Any] | None = None,
    default_model: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Resolve a model alias or literal using shared precedence."""
    from psweep.config.model_registry import parse_model_alias

    ref = stage_value or default_model
    if ref:
        return parse_model_alias(ref, models[ref]) if models and ref in models else (ref, None)
    return str(_get_llm_config(llm_config).get("model") or DEFAULT_MODEL), None


def resolve_model_name(
    stage_value: str | None,
    *,
    models: dict[str, Any] | None = None,
    llm_config: dict[str, Any] | None = None,
    default_model: str | None = None,
) -> str:
    """Resolve just the concrete name, e.g. for pricing."""
    return resolve_model_spec(
        stage_value, models=models, llm_config=llm_config, default_model=default_model
    )[0]


def detect_provider(model: str) -> str:
    """Detect a provider from ordered model markers, as a fallback only.

    Both the factory and LLMClient use this heuristic. Azure deployments
    have arbitrary names, so explicit provider/configuration wins over
    detection; only ``azure/`` identifies Azure by name.
    """
    name = model.lower()
    for provider, markers in (
        ("azure", ("azure/",)),
        ("anthropic", ("claude",)),
        ("gemini", ("gemini", "gemma")),
        ("openai", ("gpt", "o1", "o3")),
        ("meta", ("llama",)),
        ("mistral", ("mistral", "codestral")),
    ):
        if any(marker in name for marker in markers):
            return provider
    return "openai"


def resolve_llm_kwargs(
    stage_value: str | None,
    *,
    models: dict[str, Any] | None = None,
    llm_config: dict[str, Any] | None = None,
    default_model: str | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    """Resolve LLM client kwargs using one provider/credential boundary.

    A supported explicit ``provider`` overrides name detection. ``None``
    or ``"auto"`` retains configured/heuristic resolution. Credentials
    always belong to the target provider, never another configured one.

    A configured ``base_url`` retains proxy routing and its configured
    key regardless of provider/model name. Azure endpoint/version apply
    only to direct Azure routing.
    """
    if provider is not None:
        if not isinstance(provider, str) or provider.lower() not in (KNOWN_PROVIDERS | {"auto"}):
            message = "provider must be 'auto' or one of: " + ", ".join(sorted(KNOWN_PROVIDERS))
            raise ValueError(message)
        provider = provider.lower()
        if provider == "auto":
            provider = None
    cfg = _get_llm_config(llm_config)
    resolved_model, params = resolve_model_spec(
        stage_value,
        models=models,
        llm_config=cfg,
        default_model=default_model,
    )
    kwargs = _route_kwargs(resolved_model, provider, cfg)
    if params is not None:
        check_route(resolved_model, kwargs["provider"], params, proxy=bool(kwargs.get("base_url")))
        kwargs["params"] = params
    return kwargs


def _route_kwargs(resolved_model: str, provider: str | None, cfg: dict[str, Any]) -> dict[str, Any]:
    # Proxy credentials/routing apply regardless of provider or model.
    if cfg.get("base_url"):
        return {
            "model": resolved_model,
            "api_key": cfg.get("api_key"),
            "provider": provider or cfg.get("provider") or "openai",
            "base_url": cfg["base_url"],
        }

    cfg_provider = cfg.get("provider")
    target = provider or detect_provider(resolved_model)

    # Arbitrary Azure deployment names usually look like OpenAI models.
    # Use configured Azure only without an explicit provider override.
    if provider is None and cfg_provider == "azure" and target in {"openai", "azure"}:
        target = "azure"

    if cfg_provider and target == cfg_provider:
        return {
            "model": resolved_model,
            "api_key": cfg.get("api_key"),
            "provider": target,
            "azure_endpoint": cfg.get("azure_endpoint") if target == "azure" else None,
            "azure_api_version": cfg.get("azure_api_version") if target == "azure" else None,
        }

    # Cross-provider: use only the target's ambient key and settings.
    env_key = _PROVIDER_ENV_KEY.get(target)
    api_key = os.getenv(env_key) if env_key else None
    if target == "gemini" and not api_key:
        api_key = os.getenv("GOOGLE_API_KEY")
    return {
        "model": resolved_model,
        "api_key": api_key,
        "provider": target,
        "azure_endpoint": (os.getenv("AZURE_OPENAI_ENDPOINT") if target == "azure" else None),
        "azure_api_version": (os.getenv("AZURE_OPENAI_API_VERSION") if target == "azure" else None),
    }


def route_identity(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Credential-free route as resolved, preserving the breaker's existing key shape."""
    return {k: v for k, v in kwargs.items() if k not in {"api_key", "params"}}


def request_identity(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Normalized routing fields used by extraction/compilation fingerprints."""
    result = {
        k: kwargs.get(k)
        for k in ("model", "provider", "base_url", "azure_endpoint", "azure_api_version")
    }
    if "params" in kwargs:
        result["params"] = kwargs["params"]
    return result


def model_identity(
    stage_value: str | None,
    *,
    models: dict[str, Any] | None = None,
    provider: str | None = None,
) -> tuple[str, str | None, str | None, str | None]:
    """Resolved contender identity: model, provider, endpoint and canonical profile."""
    kwargs = resolve_llm_kwargs(stage_value, models=models, provider=provider)
    endpoint = kwargs.get("base_url") or kwargs.get("azure_endpoint")
    if endpoint:
        parts = urlsplit(endpoint)
        endpoint = f"{parts.scheme}://{parts.netloc}{parts.path}"
    return (
        kwargs["model"],
        kwargs.get("provider"),
        endpoint,
        canonical(kwargs["params"]) if "params" in kwargs else None,
    )


def build_llm_client(
    stage_value: str | None,
    *,
    models: dict[str, Any] | None = None,
    llm_config: dict[str, Any] | None = None,
    default_model: str | None = None,
    context_windows: dict[str, int] | None = None,
) -> Any:
    """Build a configured LLMClient for a stage's model value.

    ``context_windows`` is the run's ``model_context_windows`` map; every
    stage passes it so an over-budget request fails before it is sent.
    """
    # LLMClient imports model defaults and detection from this module.
    from .llm_client import LLMClient

    kwargs = resolve_llm_kwargs(
        stage_value,
        models=models,
        llm_config=llm_config,
        default_model=default_model,
    )
    if kwargs.get("provider") == "azure" and kwargs.get("model") == DEFAULT_MODEL:
        logger.warning(
            "Provider resolved to azure but model is still '%s'. "
            "Pin your model in run.yaml models: block or pass --model.",
            DEFAULT_MODEL,
        )
    return LLMClient(**kwargs, context_windows=context_windows)
