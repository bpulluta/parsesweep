"""Regression tests for discovery engine crawl, code-hosting retry, and checkpointing."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import psweep.discovery.engine as engine_mod
from psweep.discovery import DiscoveryEngine, DiscoveryRequest
from psweep.discovery.connectors.base import CrawlResult, DiggerArtifact
from psweep.discovery.constants import ROUTE_REASON_CRAWLED, ROUTE_REASON_PRIOR_OUTCOME
from psweep.discovery.models import CandidateScore, DiscoveryCandidate

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeConnector:
    """Digger connector stub returning a fixed artifact list."""

    def __init__(self, artifacts: list[DiggerArtifact]) -> None:
        self._artifacts = artifacts
        self.calls: list[object] = []

    def discover(self, digger_input):
        self.calls.append(digger_input)
        return CrawlResult(self._artifacts)


def _base_request(**overrides) -> DiscoveryRequest:
    params = {
        "domain": "d",
        "queries": ["q"],
        "dry_run": False,
        "robots_policy_mode": "ignore",
        "tos_policy_mode": "ignore",
    }
    params.update(overrides)
    return DiscoveryRequest(**params)


def _candidate(url: str, **overrides) -> DiscoveryCandidate:
    params = {
        "url": url,
        "source": "configured",
        "score": CandidateScore(url_signal=0.9, trust_signal=0.9),
    }
    params.update(overrides)
    return DiscoveryCandidate(**params)


# ---------------------------------------------------------------------------
# 1. Crawl
# ---------------------------------------------------------------------------


def test_crawl_disabled_never_calls_connector(monkeypatch):
    fake = _FakeConnector([])
    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: fake)
    candidates = [_candidate("https://county.gov/hub")]
    routed, errors, _, state, _ = DiscoveryEngine()._crawl_candidates(
        request=_base_request(max_depth=0), candidates=candidates
    )
    assert (routed, errors, fake.calls, state["applied"]) == (candidates, [], [], False)


def test_crawl_children_inherit_origin_attribution(monkeypatch):
    """Linked documents keep their source page's target, scope, and URL."""
    hub = "https://county.gov/hub"
    pdf = "https://county.gov/ord.pdf"
    child = "https://county.gov/codes/a.pdf"
    fake = _FakeConnector(
        [DiggerArtifact(url=child, source="http_digger", metadata={"source_url": hub})]
    )
    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: fake)
    candidates = [
        _candidate(
            hub,
            target_metadata={"label": "cty"},
            target_id="t1",
            source_scope="target",
            source_url=hub,
        ),
        _candidate(
            pdf,
            target_metadata={"label": "cty"},
            target_id="t1",
            source_scope="target",
            source_url=pdf,
        ),
    ]
    routed, errors, _, state, _ = DiscoveryEngine()._crawl_candidates(
        request=_base_request(max_depth=1), candidates=candidates
    )
    assert errors == [] and state["applied"] is True
    assert [c.url for c in routed] == [hub, pdf, child]
    assert fake.calls[0].sources == [hub]
    crawled = routed[-1]
    assert crawled.reasons == [ROUTE_REASON_CRAWLED]
    assert (crawled.target_id, crawled.source_scope, crawled.source_url) == ("t1", "target", hub)
    assert crawled.target_metadata == {"label": "cty"}


def test_configured_page_query_variants_stay_configured(monkeypatch):
    """Pagination of a configured listing is that listing; its links are not."""
    hub = "https://county.gov/list"
    page = f"{hub}?page=2#top"
    other = "https://county.gov/list/detail?page=2"
    found = "https://search.example/list"
    fake = _FakeConnector(
        [
            DiggerArtifact(url=url, source="http_digger", metadata={"source_url": src})
            for url, src in ((page, hub), (other, hub), (f"{found}?page=2", found))
        ]
    )
    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: fake)
    candidates = [
        _candidate(hub, source_scope="shared", source_url=hub),
        _candidate(found, source="serpapi", target_id="t1", source_url=found),
    ]
    routed, *_ = DiscoveryEngine()._crawl_candidates(
        request=_base_request(max_depth=2), candidates=candidates
    )
    sources = {c.url: c.source for c in routed[2:]}
    assert sources == {page: "configured", other: "http_digger", f"{found}?page=2": "http_digger"}
    assert {c.source_url for c in routed[2:4]} == {hub}


@pytest.mark.parametrize(
    ("fetched", "cause"),
    [
        (3, "budget reached (crawl.max_pages=3, runtime.max_files=1)"),
        (1, "budget reached (runtime.max_files=1)"),
    ],
)
def test_crawl_names_the_budget_that_cut_it_off(monkeypatch, fetched, cause):
    hub = "https://county.gov/list"
    artifact = DiggerArtifact(
        url=f"{hub}/a.pdf", source="http_digger", metadata={"source_url": hub}
    )

    class _Cut:
        def discover(self, _di):
            return CrawlResult([artifact], {hub}, pages_fetched=fetched)

    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: _Cut())
    _, _, notes, _, unfinished = DiscoveryEngine()._crawl_candidates(
        request=_base_request(max_depth=2, max_pages=3, max_files=1),
        candidates=[_candidate(hub)],
    )
    assert f"Crawl fetched {fetched} page(s) from 1 source page(s)" in notes[0]
    assert notes[1] == f"Crawl unfinished for 1 source page(s): {cause}; they stay incomplete."
    assert [c.url for c in unfinished] == [hub]


def test_crawl_without_exhausted_budget_reports_a_retryable_failure(monkeypatch):
    hub = "https://county.gov/list"

    class _Failed:
        def discover(self, _di):
            return CrawlResult([], {hub}, pages_fetched=0)

    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: _Failed())
    _, _, notes, _, _ = DiscoveryEngine()._crawl_candidates(
        request=_base_request(max_depth=2), candidates=[_candidate(hub)]
    )
    assert "retryable page failure" in notes[-1]


def test_crawl_connector_failure_keeps_candidates(monkeypatch):
    class _Boom:
        def discover(self, _di):
            raise RuntimeError("crawl exploded")

    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: _Boom())
    candidates = [_candidate("https://county.gov/hub")]
    routed, errors, notes, state, unfinished = DiscoveryEngine()._crawl_candidates(
        request=_base_request(max_depth=1), candidates=candidates
    )
    assert routed == candidates
    assert state["applied"] is False
    assert len(errors) == 1 and unfinished == []
    assert any("Crawl failed" in n for n in notes)


def test_crawled_links_bypass_the_search_result_download_bar(monkeypatch):
    """Crawl settings already scope crawled links; review grades them, not the URL score."""
    hub = "https://county.gov/hub"
    child = "https://county.gov/codes/a.pdf"
    weak = "https://elsewhere.example/x.pdf"
    fake = _FakeConnector(
        [DiggerArtifact(url=child, source="http_digger", metadata={"source_url": hub})]
    )
    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: fake)
    target = {"source": "serpapi", "target_id": "t1", "target_metadata": {"label": "cty"}}
    routed, *_ = DiscoveryEngine()._crawl_candidates(
        request=_base_request(max_depth=1),
        candidates=[_candidate(hub, **target), _candidate(weak, score=CandidateScore(), **target)],
    )
    assert routed[-1].reasons == [ROUTE_REASON_CRAWLED]
    assert routed[-1].score.acceptance_class() == "rejected"
    kept, notes = DiscoveryEngine._filter_candidates_for_download(routed)
    assert [c.url for c in kept] == [hub, child]
    assert "skipped 1 rejected discovered candidate(s)" in notes[0]


def test_crawl_cap_counts_only_crawled_links_per_target():
    """Per-target crawl cap; search hits, pagination and shared-listing links stay."""

    def crawled(url, target_id, source="http_digger"):
        return _candidate(url, source=source, reasons=[ROUTE_REASON_CRAWLED], target_id=target_id)

    candidates = [
        _candidate("https://a.gov/hit", source="serpapi", target_id="a"),
        crawled("https://a.gov/1.pdf", "a"),
        crawled("https://a.gov/list?page=2", "a", source="configured"),
        crawled("https://a.gov/2.pdf", "a"),
        crawled("https://b.gov/1.pdf", "b"),
        crawled("https://shared.gov/1.pdf", None),
        crawled("https://shared.gov/2.pdf", None),
    ]
    request = _base_request(selection_primary_per_target=1)
    kept, notes = DiscoveryEngine._cap_crawled_links(request=request, candidates=candidates)
    assert [c.url for c in kept] == [
        "https://a.gov/hit",
        "https://a.gov/1.pdf",
        "https://a.gov/list?page=2",
        "https://b.gov/1.pdf",
        "https://shared.gov/1.pdf",
        "https://shared.gov/2.pdf",
    ]
    assert notes == ["Crawl cap (selection.max_per_target=1) skipped 1 crawled link(s)."]
    # Capped links must not consume the crawl's raw-link budget either.
    assert DiscoveryEngine()._count_ineligible(request=request, candidates=candidates[1:]) == 1


def test_prior_outcomes_found_again_by_the_crawl_hold_their_cap_slots(monkeypatch):
    """A resumed target's earlier crawled links keep their slots; no extra link is admitted."""
    hub = "https://a.gov/hub"
    links = [f"https://a.gov/{n}.pdf" for n in range(4)]
    fake = _FakeConnector(
        [DiggerArtifact(url=u, source="http_digger", metadata={"source_url": hub}) for u in links]
    )
    monkeypatch.setattr(engine_mod, "resolve_digger_connector", lambda _p: fake)

    def prior(url):
        return _candidate(
            url, source="serpapi_google", reasons=[ROUTE_REASON_PRIOR_OUTCOME], target_id="a"
        )

    request = _base_request(max_depth=1, selection_primary_per_target=1)
    engine = DiscoveryEngine()
    routed, *_ = engine._crawl_candidates(
        request=request,
        candidates=[
            _candidate(hub, source="serpapi", target_id="a"),
            prior(links[0]),
            prior(links[2]),
        ],
    )
    assert [c.url for c in routed] == [hub, *links]
    assert [c.reasons for c in routed[1:]] == [
        [ROUTE_REASON_CRAWLED, ROUTE_REASON_PRIOR_OUTCOME],
        [ROUTE_REASON_CRAWLED],
        [ROUTE_REASON_CRAWLED, ROUTE_REASON_PRIOR_OUTCOME],
        [ROUTE_REASON_CRAWLED],
    ]
    kept, _notes = engine._cap_crawled_links(request=request, candidates=routed)
    assert [c.url for c in kept] == [hub, links[0], links[2]]


def test_crawl_cap_keeps_the_best_ranked_links_unless_prioritization_is_off():
    """A docket page lists forms first; the cap keeps keyword-matching filings in input order."""

    def crawled(name, text):
        return _candidate(
            f"https://a.gov/docket/{name}.pdf",
            source="http_digger",
            reasons=[ROUTE_REASON_CRAWLED],
            snippet=text,
            target_id="a",
        )

    candidates = [
        crawled("notice", "Notice of Hearing"),
        crawled("signin", "Sign In Sheet"),
        crawled("smith", "Public Comment - J. Smith"),
        crawled("form", "Party Status Application"),
        crawled("transcript", "Hearing Transcript"),
    ]
    ranked = _base_request(
        selection_primary_per_target=2,
        link_prioritization_keywords=["comment", "transcript"],
    )
    kept, notes = DiscoveryEngine._cap_crawled_links(request=ranked, candidates=candidates)
    assert [c.url.rsplit("/", 1)[-1] for c in kept] == ["smith.pdf", "transcript.pdf"]
    assert kept[0] is candidates[2] and notes[0].endswith("skipped 3 crawled link(s).")

    off = replace(ranked, link_prioritization_mode="off")
    kept, _notes = DiscoveryEngine._cap_crawled_links(request=off, candidates=candidates)
    assert [c.url.rsplit("/", 1)[-1] for c in kept] == ["notice.pdf", "signin.pdf"]


def test_crawl_cap_fills_slots_with_settled_links_before_ranking_new_ones():
    """A settled link that now ranks lowest still holds its slot; no extra link is admitted."""

    def crawled(name, text, *reasons):
        return _candidate(
            f"https://a.gov/{name}.pdf",
            source="http_digger",
            reasons=[ROUTE_REASON_CRAWLED, *reasons],
            snippet=text,
            target_id="a",
        )

    settled = crawled("signin", "Sign In Sheet", ROUTE_REASON_PRIOR_OUTCOME)
    candidates = [settled, crawled("comment", "Public Comment")]
    request = _base_request(
        selection_primary_per_target=1, link_prioritization_keywords=["comment"]
    )
    kept, notes = DiscoveryEngine._cap_crawled_links(request=request, candidates=candidates)
    assert kept == [settled]
    assert notes == ["Crawl cap (selection.max_per_target=1) skipped 1 crawled link(s)."]


# ---------------------------------------------------------------------------
# 2. Post-review retry cap
# ---------------------------------------------------------------------------


def _uncurated_record(label: str, url: str) -> dict[str, object]:
    return {
        "url": url,
        "status": "downloaded",
        "review_selected": False,
        "target_id": label,
        "target_metadata": {"label": label},
    }


def _run_code_hosting_retry():
    """Run the code-hosting retry with a fake seeker; return #targets queried."""
    engine = DiscoveryEngine()

    class _FakeSeeker:
        instances: list[_FakeSeeker] = []

        def __init__(self, **_kwargs):
            self.queries: list[str] = []
            self.queries_run = 0
            _FakeSeeker.instances.append(self)

        def discover(self, seeker_input):
            self.queries_run += 1
            self.queries.extend(seeker_input.queries)
            return []  # no results -> no downloads, isolates the target count

    import psweep.discovery.connectors.serpapi_seeker as ss_mod

    _FakeSeeker.instances = []
    orig = ss_mod.SerpApiSeeker
    ss_mod.SerpApiSeeker = _FakeSeeker
    try:
        records = [
            _uncurated_record("a", "https://municode.com/a/x"),
            _uncurated_record("b", "https://municode.com/b/x"),
            _uncurated_record("c", "https://municode.com/c/x"),
        ]
        request = _base_request(
            link_prioritization_domain_scores={"municode.com": 1.0},
        )
        engine._retry_failed_targets_on_code_hosting(
            request=request,
            download_records=records,
            notes=[],
            documents_dir=Path("/tmp"),
            classifier_keywords=["oil"],
        )
    finally:
        ss_mod.SerpApiSeeker = orig
    # One seeker instance per run; count how many targets it queried.
    return sum(len(s.queries) for s in _FakeSeeker.instances)


def test_code_hosting_retry_queries_every_failed_target():
    assert _run_code_hosting_retry() == 3


@pytest.mark.parametrize(("goal", "expected_queries"), [(0.75, 0), (None, 1)])
def test_code_hosting_retry_respects_coverage_goal_without_changing_legacy_mode(
    monkeypatch, tmp_path, goal, expected_queries
):
    import psweep.discovery.connectors.serpapi_seeker as ss_mod

    queries = []
    instances = []

    class _Seeker:
        def __init__(self, **_kwargs):
            self.queries_run = 0
            instances.append(self)

        def discover(self, seeker_input):
            self.queries_run += 1
            queries.extend(seeker_input.queries)
            return []

    monkeypatch.setattr(ss_mod, "SerpApiSeeker", _Seeker)
    review = {
        "document_description": "Evidence for {label}",
        "keep_top": 4,
        "coverage": {
            label: f"Evidence for {label}"
            for label in ("online", "instant", "structural", "electrical")
        },
    }
    if goal is not None:
        review["coverage_goal"] = goal
    records = [
        {
            "url": "https://local.gov/permit.pdf",
            "status": "downloaded",
            "review_selected": True,
            "review_is_primary": True,
            "target_id": "target-1",
            "review_evidence": {
                "coverage": {
                    label: {"quote": "Verified source passage"}
                    for label in ("online", "instant", "structural")
                }
            },
        },
        _uncurated_record("target-1", "https://library.municode.com/tx/example/codes/x"),
    ]

    DiscoveryEngine()._retry_failed_targets_on_code_hosting(
        request=_base_request(
            link_prioritization_domain_scores={"municode.com": 1.0},
            document_review=review,
        ),
        download_records=records,
        notes=[],
        documents_dir=tmp_path,
        classifier_keywords=["solar"],
    )

    assert len(queries) == expected_queries
    assert len(instances) == expected_queries


def test_js_shell_retry_skips_target_after_coverage_goal_is_met(monkeypatch, tmp_path):
    from psweep.discovery import connectors

    calls = []

    def record_resolve(provider: str) -> None:
        calls.append(provider)

    monkeypatch.setattr(
        connectors,
        "resolve_digger_connector",
        record_resolve,
    )
    coverage = {
        label: f"Evidence for {label}"
        for label in ("online", "instant", "structural", "electrical")
    }
    request = _base_request(
        link_prioritization_domain_scores={"municode.com": 1.0},
        browser_escalation=True,
        document_classifier={"nice_to_have_keywords": ["solar"]},
        document_review={
            "document_description": "Evidence for {label}",
            "keep_top": 4,
            "coverage": coverage,
            "coverage_goal": 0.75,
        },
    )
    shell = _shell_record("target-1", "https://library.municode.com/tx/example/codes/x", tmp_path)
    primary = {
        "url": "https://local.gov/permit.pdf",
        "status": "downloaded",
        "review_selected": True,
        "review_is_primary": True,
        "target_id": "target-1",
        "review_evidence": {
            "coverage": {
                label: {"quote": "Verified source passage"}
                for label in ("online", "instant", "structural")
            }
        },
    }

    output, notes = DiscoveryEngine()._retry_js_shells_with_digger(
        request=request,
        download_records=[primary, shell],
        notes=[],
        documents_dir=tmp_path,
    )

    assert output == [primary, shell]
    assert notes == []
    assert calls == []


_CODE_HOST_SCORES = {
    "municode.com": 0.2,
    ".gov": 0.15,
    ".us": 0.15,
    "spam-codes.com": -0.3,
    "zeroed.com": 0.0,
}
_CODE_HOST_URLS = {
    "subdomain": "https://library.municode.com/tx/austin/codes",
    "exact": "https://municode.com/ca/fresno/codes",
    "lookalike": "https://notmunicode.com.evil.org/x/y/z",
    "suffix_gov": "https://county.example.gov/zoning/code/ch1",
    "suffix_us": "https://town.example.us/zoning/code/ch1",
    "negative": "https://spam-codes.com/a/b/c",
    "zero": "https://zeroed.com/a/b/c",
}


def _shell_record(label: str, url: str, tmp_path: Path) -> dict[str, object]:
    page = tmp_path / f"{label}.html"
    page.write_text("<html></html>")
    return {**_uncurated_record(label, url), "path": str(page)}


def test_code_host_domains_are_positive_host_entries_only():
    request = _base_request(
        link_prioritization_domain_scores={
            **_CODE_HOST_SCORES,
            " MuniCode.com. ": 0.1,
        }
    )
    assert DiscoveryEngine._code_host_domains(request) == ("municode.com",)
    assert DiscoveryEngine._code_host_domains(_base_request()) == ()


def test_code_hosting_retry_targets_only_code_host_entries(monkeypatch, tmp_path):
    import psweep.discovery.connectors.serpapi_seeker as ss_mod

    queries: list[str] = []

    class _Seeker:
        queries_run = 0

        def __init__(self, **_kwargs):
            pass

        def discover(self, seeker_input):
            queries.extend(seeker_input.queries)
            return []

    monkeypatch.setattr(ss_mod, "SerpApiSeeker", _Seeker)
    DiscoveryEngine()._retry_failed_targets_on_code_hosting(
        request=_base_request(link_prioritization_domain_scores=_CODE_HOST_SCORES),
        download_records=[_uncurated_record(label, url) for label, url in _CODE_HOST_URLS.items()],
        notes=[],
        documents_dir=tmp_path,
        classifier_keywords=["zoning"],
    )
    scoped = sorted(q.split()[0] for q in queries)
    assert scoped == [
        "site:library.municode.com/tx/austin/codes",
        "site:municode.com/ca/fresno/codes",
    ]


def test_js_shell_retry_targets_only_code_host_entries(monkeypatch, tmp_path):
    import psweep.discovery.connectors.digger as digger_mod

    crawled: list[str] = []

    class _Digger:
        def discover(self, digger_input):
            crawled.extend(digger_input.sources)
            return CrawlResult(artifacts=[])

        def supports_provider(self, provider: str) -> bool:
            return provider == "http"

    monkeypatch.setattr(digger_mod, "HttpDiggerConnector", _Digger)
    DiscoveryEngine()._retry_js_shells_with_digger(
        request=_base_request(
            link_prioritization_domain_scores=_CODE_HOST_SCORES,
            browser_escalation=True,
            document_classifier={"nice_to_have_keywords": ["zoning"]},
        ),
        download_records=[
            _shell_record(label, url, tmp_path) for label, url in _CODE_HOST_URLS.items()
        ],
        notes=[],
        documents_dir=tmp_path,
    )
    assert sorted(crawled) == sorted([_CODE_HOST_URLS["subdomain"], _CODE_HOST_URLS["exact"]])


def test_suffix_only_domain_scores_skip_paid_retries(monkeypatch, tmp_path):
    engine = DiscoveryEngine()
    calls: list[str] = []
    monkeypatch.setattr(
        engine,
        "_retry_failed_targets_on_code_hosting",
        lambda **kw: calls.append("serpapi") or (kw["download_records"], kw["notes"]),
    )
    monkeypatch.setattr(
        engine,
        "_retry_js_shells_with_digger",
        lambda **kw: (kw["download_records"], kw["notes"]),
    )
    request = _base_request(link_prioritization_domain_scores={".gov": 0.15, "bad.com": -0.2})
    engine._run_post_review_retries(
        request=request,
        download_records=[],
        notes=[],
        documents_dir=tmp_path,
        classifier_keywords=["zoning"],
    )
    assert calls == []


def test_request_has_no_unwired_retry_target_cap():
    from dataclasses import fields

    assert "retry_max_retry_targets" not in {f.name for f in fields(DiscoveryRequest)}
    assert not hasattr(engine_mod, "_RetryBudget")


# ---------------------------------------------------------------------------
# 3. Incremental checkpointing
# ---------------------------------------------------------------------------


def test_checkpoint_persisted_once_after_curation(tmp_path, monkeypatch):
    """Completed target entries share one atomic snapshot after publication."""
    engine = DiscoveryEngine()

    monkeypatch.chdir(tmp_path)
    dom = tmp_path / "outputs" / "d" / "discovered"
    labels = ("alpha", "beta", "gamma")

    def _download(*, request, candidates, documents_dir, max_downloads, reusable):
        records = []
        for label in labels:
            path = documents_dir / f"{label}.pdf"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic document")
            records.append(
                {
                    "url": f"https://x/{label}.pdf",
                    "status": "downloaded",
                    "target_id": label,
                    "target_metadata": {"label": label},
                    "path": str(path),
                    "relative_path": path.name,
                }
            )
        return records, [], []

    monkeypatch.setattr(
        engine,
        "_filter_candidates_for_download",
        lambda candidates: (candidates, []),
    )
    monkeypatch.setattr(engine, "_download_candidates", _download)

    # Spy on checkpoint saves: avoid repeated whole-file rewrites per target.
    save_calls: list[int] = []
    orig_save = DiscoveryEngine._save_checkpoint_entries

    def _spy_save(path, new_entries, **kwargs):
        save_calls.append(len(new_entries))
        return orig_save(path, new_entries, **kwargs)

    monkeypatch.setattr(DiscoveryEngine, "_save_checkpoint_entries", staticmethod(_spy_save))

    request = _base_request(sources=["https://x/a.pdf"], queries=[])
    engine.run(request)

    assert save_calls == [3]

    # Final on-disk state: one entry per completed target.
    checkpoint_path = dom / "checkpoint.json"
    data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert set(data["entries"].keys()) == {"alpha", "beta", "gamma"}
    for entry in data["entries"].values():
        assert entry["download_count"] == 1


def test_matches_domain_pattern_with_leading_dot():
    """Verify leading-dot patterns match hostname suffixes correctly."""
    from psweep.discovery.urls import matches_domain_pattern

    # Leading-dot patterns match any host ending with the pattern
    assert matches_domain_pattern("example.gov", ".gov")
    assert matches_domain_pattern("foo.bar.gov", ".gov")
    assert matches_domain_pattern("gov", ".gov") is False

    # Non-leading-dot patterns match exact host or any subdomain
    assert matches_domain_pattern("example.gov", "gov")
    assert matches_domain_pattern("example.com", "example.com")
    assert matches_domain_pattern("sub.example.com", "example.com")
    assert matches_domain_pattern("other.com", "example.com") is False
    # But not a bare match without subdomain relation
    assert matches_domain_pattern("gov.example", "gov") is False

    # Case insensitivity
    assert matches_domain_pattern("EXAMPLE.GOV", ".gov")
    assert matches_domain_pattern("EXAMPLE.COM", "example.com")

    # Trailing dot handling (normalized away)
    assert matches_domain_pattern("example.gov.", ".gov")
    assert matches_domain_pattern("example.com.", "example.com")
