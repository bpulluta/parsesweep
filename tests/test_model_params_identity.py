"""Cache identities of every model-alias consumer: stable without params, scoped with them."""

from pathlib import Path
from types import SimpleNamespace

from psweep.compilation.reconciliation import resolve_model
from psweep.discovery.document_reviewer import DocumentReviewer
from psweep.discovery.publication import effective_discovery_fingerprint
from psweep.extraction.llm_factory import resolve_llm_kwargs
from psweep.extraction.page_locator import PageLocator
from psweep.extraction.transcription import Transcriber
from psweep.pipeline import _extraction_fingerprints
from psweep.validation.judge import judge_identity


def identities(tmp_path, monkeypatch, models):
    cfg = {"provider": "openai", "base_url": "https://proxy.invalid/v1"}
    monkeypatch.setattr("psweep.utils.config.get_config", lambda: SimpleNamespace(llm_config=cfg))
    inputs = {"models": models, "model": "primary", "page_targeting": {"enabled": True}}
    route = resolve_llm_kwargs("primary", models=models)
    loc = resolve_llm_kwargs("secondary", models=models)
    file = tmp_path / "source"
    file.write_bytes(b"fixture")
    doc = Path("source.txt")
    reviewer = DocumentReviewer(document_description="rates", model="primary", models=models)
    return {
        "extraction": _extraction_fingerprints(
            inputs, route, loc, file, [doc], {doc: "digest"}, {}, {}, None, {}, {doc: None}, {}
        )[doc],
        "locator": PageLocator("rates", model="secondary", models=models)._fingerprint(),
        "review": reviewer._cache_key(str(file)),
        "breaker": reviewer._route_key("primary"),
        "reconciliation": resolve_model({}, inputs)[1],
        "judge": judge_identity("primary", models=models),
        "transcription": Transcriber(route, max_concurrent=1).identity,
        "discovery": effective_discovery_fingerprint(
            {"models": models, "document_review": {"model": "primary"}}
        ),
    }


def test_no_params_goldens(tmp_path, monkeypatch):
    models = dict.fromkeys(("primary", "secondary"), "gpt-6.2-sol")
    route = {"model": "gpt-6.2-sol", "provider": "openai", "base_url": "https://proxy.invalid/v1"}
    assert identities(tmp_path, monkeypatch, models) == {
        "extraction": "f622706bc95817c5ab105c1aed90ff7c8b5c6f5bb010de00dfbe3f11693ac6c3",
        "locator": "8d429765df8cacb670f7a4053cc2c55c5bd0fb3507fd302750f0a45abc2449eb",
        "review": "a37df63df6b00453e86e3cf0746ecd9cfdce4689571d0cd5729d3093b68e6a9f",
        "breaker": (
            '{"base_url": "https://proxy.invalid/v1", "model": "gpt-6.2-sol", "provider": "openai"}'
        ),
        "reconciliation": {**route, "azure_endpoint": None, "azure_api_version": None},
        "judge": route,
        "transcription": "transcript:gpt-6.2-sol:v1",
        "discovery": "7df43eec2b09e6a5088c3b2c03d6e6450b4b5d1a2e71d64742883c15a5c158d8",
    }


def test_profiles_only_invalidate_the_consumers_of_that_alias(tmp_path, monkeypatch):
    models = dict.fromkeys(("primary", "secondary"), "gpt-6.2-sol")
    bare = identities(tmp_path, monkeypatch, models)
    for alias, affected in (
        (
            "primary",
            {"extraction", "review", "reconciliation", "judge", "transcription", "discovery"},
        ),
        ("secondary", {"extraction", "locator"}),
    ):
        changed = identities(
            tmp_path,
            monkeypatch,
            {**models, alias: {"model": models[alias], "params": {"reasoning_effort": "medium"}}},
        )
        assert {k for k in bare if bare[k] != changed[k]} == affected
