"""Parse string or profiled model aliases. The factory owns client routing."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from psweep.extraction import llm_factory
from psweep.extraction.request_params import check_static


class ModelRegistryError(ValueError):
    """Report invalid aliases or references at the loader boundary."""


def parse_model_alias(name: str, value: Any) -> tuple[str, dict[str, Any] | None]:
    """Parse both spellings through the same load-time validator."""
    if not isinstance(name, str) or not name.strip():
        raise ModelRegistryError(f"models: alias names must be non-empty strings (got {name!r})")
    path = f"models.{name}"
    params = None
    if isinstance(value, Mapping):
        extra = value.keys() - {"model", "params"}
        if extra:
            raise ModelRegistryError(f"{path}: unknown keys {', '.join(sorted(map(str, extra)))}")
        if "params" not in value:
            raise ModelRegistryError(f"{path}: use the string form for a model without params")
        params = value["params"]
        if not isinstance(params, Mapping) or not params:
            raise ModelRegistryError(f"{path}.params: expected a non-empty mapping")
        try:
            check_static(name, params)
        except ValueError as exc:
            raise ModelRegistryError(str(exc)) from exc
        params = deepcopy(dict(params))
        value = value.get("model")
        path += ".model"
    if not isinstance(value, str) or not value.strip():
        raise ModelRegistryError(f"{path}: expected a non-empty model string")
    return value, params


@dataclass(frozen=True)
class ModelDefinition:
    """Identify a reference and its concrete client model."""

    tier: str
    model: str
    params: Mapping[str, Any] | None = None


class ModelRegistry:
    """Resolve aliases and validate model references."""

    def __init__(
        self,
        tiers: Mapping[str, ModelDefinition] | None = None,
        llm_config: Mapping[str, Any] | None = None,
    ) -> None:
        """Store aliases and distinguish omitted/empty credentials."""
        self._tiers = dict(tiers or {})
        self._llm_config = dict(llm_config) if llm_config is not None else None

    @classmethod
    def from_config(
        cls,
        config_dict: Mapping[str, Any] | None,
        llm_config: Mapping[str, Any] | None = None,
    ) -> ModelRegistry:
        """Build from the strict loader's alias map."""
        cfg = config_dict or {}
        if "model_defaults" in cfg:
            message = (
                "'model_defaults' is not supported; set each stage's 'model' "
                "to a model string or alias instead"
            )
            raise ModelRegistryError(message)
        models = cfg.get("models")
        if models is None:
            models = {}
        if not isinstance(models, Mapping):
            message = "'models' must be a mapping of alias-name -> model-name"
            raise ModelRegistryError(message)
        tiers = {}
        for name, value in models.items():
            model, params = parse_model_alias(name, value)
            tiers[name] = ModelDefinition(name, model.strip(), params)
        return cls(tiers, llm_config)

    def get_model(self, tier_name: str | None) -> ModelDefinition:
        """Resolve an alias, literal, or omitted environment model."""
        if tier_name is not None and not isinstance(tier_name, str):
            message = f"Model reference must be a string or None (got {tier_name!r})"
            raise ModelRegistryError(message)
        if not tier_name or not tier_name.strip():
            model = llm_factory.resolve_model_name(None, llm_config=self._llm_config)
            return ModelDefinition(tier=model, model=model)
        if tier_name in self._tiers:
            return self._tiers[tier_name]
        return ModelDefinition(tier=tier_name, model=tier_name)

    def validate(self, *, references: Iterable[str | None] | None = None) -> None:
        """Validate aliases and references."""
        self._validate_structure()
        for ref in references or []:
            if ref is not None and (not isinstance(ref, str) or not ref.strip()):
                message = f"Model reference must be a non-empty string (got {ref!r})"
                raise ModelRegistryError(message)

    def _validate_structure(self) -> None:
        for name, definition in self._tiers.items():
            parse_model_alias(
                name,
                definition.model
                if definition.params is None
                else {"model": definition.model, "params": definition.params},
            )


__all__ = [
    "ModelDefinition",
    "ModelRegistry",
    "ModelRegistryError",
]
