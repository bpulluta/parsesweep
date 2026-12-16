"""Regression coverage for bounded, isolated, auditable document review."""

from __future__ import annotations

import hashlib
import json
import os
import signal
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Lock

from discovery_helpers import MeteredReviewClient
import pytest

from psweep.discovery import document_reviewer
from psweep.discovery.document_reviewer import DocumentReviewer
from psweep.utils.retry import is_retryable
from psweep.extraction import document_utils, llm_factory

_EXTRACT_TEXT = document_utils.extract_text_from_document

_EVIDENCE = {
    "identity_quote": "fixture document",
    "content_quote": "fixture document",
    "scope": {"value": "fixture scope", "quote": "fixture document"},
    "claim_kind": {"value": "direct", "quote": "fixture document"},
    "source_date": None,
    "coverage": {},
}
_GRADE = {
    "evidence": _EVIDENCE,
    "is_primary": True,
    "relevance": 0.9,
    "doc_kind": "record",
    "reason": "fixture",
}
_REPLY = {"doc_kind": "record", "reason": "fixture", "grade": 4, "evidence": _EVIDENCE}


@pytest.fixture(autouse=True)
def _fake_external_inputs(monkeypatch):
    """Use only local, deterministic text and model resolution."""
    monkeypatch.setattr(
        llm_factory,
        "resolve_llm_kwargs",
        lambda *_args, **_kwargs: {"model": "fixture", "provider": "fixture"},
    )
    monkeypatch.setattr(
        document_utils,
        "extract_text_from_document",
        lambda path: f"{path.read_text()} " + "fixture document " * 100,
    )


def _record(tmp_path, name="report.pdf"):
    path = tmp_path / name
    path.write_text(f"document {name}", encoding="utf-8")
    return {"status": "downloaded", "path": str(path)}


def _stub_reviewer(**kwargs):
    reviewer = DocumentReviewer(
        document_description="records",
        deduplicate_redundant=False,
        **kwargs,
    )
    reviewer._client = object()
    reviewer._grade = lambda *_args, **_kwargs: dict(_GRADE)
    return reviewer


@contextmanager
def _deadline():
    """Interrupt a zero-step sampler loop without leaving a hung thread."""
    if not hasattr(signal, "setitimer"):
        pytest.skip("bounded sampler timeout requires POSIX timers")

    def _timeout(_signum, _frame):
        raise TimeoutError("sampler did not terminate")

    previous = signal.signal(signal.SIGALRM, _timeout)
    signal.setitimer(signal.ITIMER_REAL, 1)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("max_chars", [1, 5, 41, 42, 43, 50, 100])
def test_tiny_keyword_sampler_terminates_and_is_bounded(max_chars):
    """Tiny budgets and many keywords cannot create zero-step searches."""
    reviewer = DocumentReviewer(
        document_description="records",
        max_chars=max_chars,
        review_keywords=["needle"] * 200,
    )
    text = "needle " * 1000
    with _deadline():
        sample = reviewer._build_review_sample(text)
    assert 0 < len(sample) <= max_chars
    assert sample == reviewer._build_review_sample(text)


@pytest.mark.parametrize("max_chars", [0, -1, True, 1.5, "100"])
def test_direct_constructor_rejects_invalid_sample_budget(max_chars):
    """Direct callers receive the same positive-integer budget guarantee."""
    with pytest.raises(ValueError, match="max_chars"):
        DocumentReviewer(document_description="records", max_chars=max_chars)


def test_grade_cache_is_content_addressed_across_paths(tmp_path):
    """Identical text in another run directory reuses the stored grade."""
    cache = tmp_path / ".review_cache"
    for run in ("run1", "run2"):
        (tmp_path / run).mkdir()
    first, second = _record(tmp_path / "run1"), _record(tmp_path / "run2")
    _stub_reviewer(cache_dir=cache).review([first], [])
    reviewer = _stub_reviewer(cache_dir=cache)

    def _unexpected(*_args, **_kwargs):
        raise AssertionError("identical content must reuse the grade")

    reviewer._grade = _unexpected
    reviewer.review([second], [])
    assert second["review_cached"] is True
    assert second["review_grade"] == _GRADE
    assert [path.parent for path in cache.iterdir()] == [cache]


def test_grade_cache_write_failure_is_not_a_review_failure(tmp_path, monkeypatch):
    """An unwritable cache only costs a regrade on the next run."""
    record = _record(tmp_path)

    def _fail_replace(_self, _target):
        raise OSError("simulated replacement failure")

    monkeypatch.setattr(Path, "replace", _fail_replace)
    _stub_reviewer(cache_dir=tmp_path / ".review_cache").review([record], [])
    assert not record.get("review_failed")
    assert record["review_selected"] is True


def test_changed_content_with_identical_stat_invalidates_grade(tmp_path):
    """Size and timestamp equality cannot disguise changed document text."""
    record = _record(tmp_path)
    reviewer = _stub_reviewer(cache_dir=tmp_path / ".review_cache")
    reviewer.review([record], [])
    path = Path(record["path"])
    previous = path.stat()
    content = path.read_bytes()
    path.write_bytes(b"X" * len(content))
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    seen = []

    def _grade(*args, **kwargs):
        seen.append(args[0])
        return dict(_GRADE)

    reviewer._grade = _grade
    reviewer.review([record], [])
    assert seen == [document_utils.extract_text_from_document(path)]
    assert record["review_cached"] is False


def test_markup_only_change_reuses_grade_and_text_change_regrades(tmp_path, monkeypatch):
    """A re-download whose markup changed but whose text did not reuses its grade."""
    monkeypatch.setattr(document_utils, "extract_text_from_document", _EXTRACT_TEXT)
    body = "<p>" + "fixture document reports the facility status. " * 20 + "</p>"

    def _page(name, token, text=body):
        path = tmp_path / name
        path.write_text(
            f'<html><head><meta name="csrf" content="{token}"><script>var n="{token}";</script>'
            f"</head><body>{text}</body></html>",
            encoding="utf-8",
        )
        return {"status": "downloaded", "path": str(path)}

    first, markup, changed = (
        _page("first.html", "a1"),
        _page("markup.html", "b2"),
        _page("changed.html", "a1", body.replace("status", "closure")),
    )
    assert Path(first["path"]).read_bytes() != Path(markup["path"]).read_bytes()
    cache = tmp_path / ".review_cache"
    _stub_reviewer(cache_dir=cache).review([first], [])
    seen = []

    def _grade(text, **_kwargs):
        seen.append(text)
        return dict(_GRADE)

    reviewer = _stub_reviewer(cache_dir=cache)
    reviewer._grade = _grade
    reviewer.review([markup, changed], [])
    assert markup["review_cached"] is True
    assert changed["review_cached"] is False
    assert len(seen) == 1 and "closure" in seen[0]


def test_selection_changes_reuse_raw_grade(tmp_path):
    """Selection controls are not inputs to the raw LLM grade cache."""
    record = _record(tmp_path)
    cache = tmp_path / ".review_cache"
    _stub_reviewer(keep_top=1, cache_dir=cache).review([record], [])
    reviewer = _stub_reviewer(keep_top=2, cache_dir=cache)

    def _unexpected(*args, **kwargs):
        raise AssertionError("selection-only change must reuse grade")

    reviewer._grade = _unexpected
    reviewer.review([record], [])
    assert record["review_cached"] is True


@pytest.mark.parametrize(
    "config",
    [{"max_chars": 100}, {"review_keywords": ["needle"]}],
)
def test_sampling_config_invalidates_raw_grade(tmp_path, config):
    """Effective sampling configuration participates in cache identity."""
    record = _record(tmp_path)
    cache = tmp_path / ".review_cache"
    _stub_reviewer(cache_dir=cache).review([record], [])
    reviewer = _stub_reviewer(cache_dir=cache, **config)
    reviewer.review([record], [])
    assert record["review_cached"] is False


def test_resolved_model_identity_is_not_stale(monkeypatch):
    """A resolver change is reflected even when reusing a reviewer object."""
    reviewer = _stub_reviewer()
    first = reviewer._cache_key("text")
    monkeypatch.setattr(
        llm_factory,
        "resolve_llm_kwargs",
        lambda *_args, **_kwargs: {
            "model": "different",
            "provider": "fixture",
        },
    )
    assert reviewer._cache_key("text") != first


@pytest.mark.parametrize(
    "reply",
    [
        {**_REPLY, "grade": "4"},
        {**_REPLY, "grade": True},
        {**_REPLY, "grade": 4.0},
        {**_REPLY, "grade": 5},
        {**_REPLY, "grade": -1},
        {**_REPLY, "grade": None},
        {**_REPLY, "doc_kind": []},
        {**_REPLY, "reason": None},
        _GRADE,
    ],
)
def test_invalid_grade_fails_explicitly_and_retains_usage(tmp_path, reply):
    """Bad grade fields never become truthy selections or erase usage."""
    record = _record(tmp_path)

    class Client(MeteredReviewClient):
        def respond(self, **kwargs):
            return {
                "data": reply,
                "cost": 0.25,
                "input_tokens": 10,
                "output_tokens": 3,
            }

    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = Client()
    output, _notes = reviewer.review([record], [])
    assert output is not None
    assert record["review_failed"] is True
    assert record["review_selected"] is False
    assert "grade" in record["review_error"]
    costs = reviewer.get_costs()
    assert costs["total_cost_usd"] == 0.5
    assert costs["total_input_tokens"] == 20
    assert costs["total_output_tokens"] == 6
    assert costs["llm_calls"] == 2


def test_invalid_grade_is_retried_once(tmp_path):
    """A malformed first grade does not fail (and block) the target."""
    record = _record(tmp_path)
    replies = [{**_REPLY, "grade": "4"}, _REPLY]

    class Client(MeteredReviewClient):
        def respond(self, **kwargs):
            return {"data": replies.pop(0)}

    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = Client()
    reviewer.review([record], [])
    assert not record.get("review_failed")
    assert reviewer.get_costs()["llm_calls"] == 2


def test_parallel_grades_accumulate_all_returned_usage(tmp_path):
    """Concurrent valid and invalid grades retain exact response usage."""
    records = [_record(tmp_path, f"report{i}.pdf") for i in range(4)]
    barrier = Barrier(4)
    calls = []
    lock = Lock()

    class Client(MeteredReviewClient):
        def respond(self, **kwargs):
            with lock:
                calls.append(None)
                first_round = len(calls) <= 4
            invalid = barrier.wait(timeout=5) == 0 if first_round else True
            return {
                "data": {**_REPLY, "grade": "4"} if invalid else _REPLY,
                "cost": 0.125,
                "input_tokens": 11,
                "output_tokens": 7,
            }

    reviewer = DocumentReviewer(
        document_description="records",
        deduplicate_redundant=False,
    )
    reviewer._client = Client()
    reviewer.review(records, [])
    costs = reviewer.get_costs()
    assert costs["total_cost_usd"] == 0.625
    assert costs["llm_calls"] == 5
    assert costs["total_input_tokens"] == 55
    assert costs["total_output_tokens"] == 35
    assert sum(record.get("review_failed", False) for record in records) == 1
    assert all(not record["review_selected"] for record in records if record.get("review_failed"))


def test_llm_exception_is_sanitized_and_usage_is_unknown(tmp_path):
    """An exception carries no invented usage or leaked provider message."""
    record = _record(tmp_path)

    class Client(MeteredReviewClient):
        def respond(self, **kwargs):
            raise RuntimeError("api_key=never-expose-this https://x/?token=secret")

    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = Client()
    reviewer.review([record], [])
    assert record["review_failed"] is True
    assert record["review_usage_unknown"] is True
    assert "never-expose" not in record["review_error"]
    assert "secret" not in record["review_error"]
    costs = reviewer.get_costs()
    assert costs["total_cost_usd"] == 0
    assert costs["total_input_tokens"] == 0
    assert costs["total_output_tokens"] == 0
    assert costs["usage_unknown_calls"] == 1


def test_llm_failure_reports_sanitized_provider_category(tmp_path):
    """The review error names the provider category, never provider text."""
    from psweep.extraction.llm_client import LLMClient

    record = _record(tmp_path)
    provider = RuntimeError("Rate limit reached for org-synthetic at https://x/?token=secret")

    class Client(MeteredReviewClient):
        def respond(self, **kwargs):
            raise LLMClient._provider_error(provider)

    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = Client()
    reviewer.review([record], [])
    assert record["review_error"] == ("LLM grade call failed: rate limit (ExtractionError)")
    for leaked in ("org-synthetic", "token", "secret", "https://"):
        assert leaked not in record["review_error"]


def test_pending_grade_futures_are_bounded(tmp_path, monkeypatch):
    """The existing four-worker window does not enqueue the whole target."""
    records = [_record(tmp_path, f"report{i}.pdf") for i in range(40)]
    state = {"pending": 0, "maximum": 0, "submitted": 0}

    class TrackedFuture(Future):
        def result(self, timeout=None):
            state["pending"] -= 1
            return super().result(timeout=timeout)

    class Executor:
        def __init__(self, max_workers):
            assert max_workers == 4

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, fn, /, *args, **kwargs):
            state["pending"] += 1
            state["submitted"] += 1
            state["maximum"] = max(state["maximum"], state["pending"])
            future = TrackedFuture()
            future.set_result(fn(*args, **kwargs))
            return future

    monkeypatch.setattr("psweep.discovery.concurrency.ThreadPoolExecutor", Executor)
    reviewer = _stub_reviewer()
    reviewer.review(records, [])
    assert state["maximum"] <= 4
    assert state["submitted"] == len(records)
    assert all(not record.get("review_failed") for record in records)


def test_client_setup_failure_is_explicit_and_sanitized(tmp_path):
    """Setup errors do not leak credentials into records or notes."""
    records = [_record(tmp_path)]
    reviewer = DocumentReviewer(document_description="records")

    def _unavailable():
        raise ValueError("api_key=private")

    reviewer._ensure_client = _unavailable
    _downloads, notes = reviewer.review(records, [])
    assert records[0]["review_failed"] is True
    assert records[0]["review_selected"] is False
    assert "private" not in records[0]["review_error"]
    assert "private" not in " ".join(notes)
    assert reviewer.get_costs()["llm_calls"] == 0


def test_invalid_cached_grade_is_regraded(tmp_path):
    """A matching cache key cannot make a malformed grade trustworthy."""
    record = _record(tmp_path)
    cache = tmp_path / ".review_cache"
    reviewer = _stub_reviewer(cache_dir=cache)
    reviewer.review([record], [])
    (entry,) = cache.iterdir()
    payload = json.loads(entry.read_text())
    payload["llm"]["is_primary"] = "false"
    entry.write_text(json.dumps(payload), encoding="utf-8")
    reviewer.review([record], [])
    assert record["review_cached"] is False
    assert record["review_is_primary"] is True
    assert not record.get("review_failed")


@pytest.mark.parametrize(
    ("keywords", "expected"),
    [
        (
            [],
            "02277c818414d1c1a0e218187e5146835cde8e4e6b0880225d0cf63b3669ce9f",
        ),
        (
            ["compressor", "setback"],
            "173fb9979f8e8608b1a5182ba0ccf6cc3b5a762da57e786f7f753cc3914c6249",
        ),
    ],
)
def test_normal_sampling_remains_byte_identical(keywords, expected):
    """The budget guard does not change normal pre-fix samples."""
    marker = "Compressor SENTINEL_TOKEN "
    text = "x" * 30000 + marker + "x" * (30000 - len(marker))
    reviewer = DocumentReviewer(
        document_description="records",
        max_chars=2000,
        review_keywords=keywords,
    )
    sample = reviewer._build_review_sample(text)
    assert hashlib.sha256(sample.encode()).hexdigest() == expected


def test_unreadable_document_is_a_terminal_skip_with_one_note(tmp_path, monkeypatch):
    """Too little text is a terminal skip, not an error, with one aggregated note."""
    monkeypatch.setattr(document_utils, "extract_text_from_document", lambda _path: "")
    records = [_record(tmp_path, f"r{i}.pdf") for i in range(2)]
    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = object()
    _, notes = reviewer.review(records, [])
    for record in records:
        assert record["status"] == "skipped_unreadable"
        assert record["review_selected"] is False
        assert not record.get("review_failed") and not is_retryable(record)
    assert [n for n in notes if "too little text" in n] == [
        (
            "2 document(s) had too little text to review; "
            "JS-rendered pages need discovery.crawl.browser_escalation."
        )
    ]


def test_failed_text_extraction_is_a_terminal_skip(tmp_path, monkeypatch):
    """Failing extraction is unreadable content, not a retryable error."""

    def _raise(_path):
        raise ValueError("corrupt")

    sampler = document_reviewer.ContentSampler
    monkeypatch.setattr(document_utils, "extract_text_from_document", _raise)
    monkeypatch.setattr(sampler, "extract_text", staticmethod(_raise))
    record = _record(tmp_path)
    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = object()
    _, notes = reviewer.review([record], [])
    assert record["status"] == "skipped_unreadable"
    assert record["reason"] == "document text extraction failed"
    assert not record.get("review_failed") and not is_retryable(record)
    assert reviewer.get_costs()["llm_calls"] == 0
    assert any("too little text" in note for note in notes)


def test_file_missing_at_review_is_a_terminal_skip(tmp_path, monkeypatch):
    """A file that cannot be read is unreadable content, not a failed review."""
    monkeypatch.setattr(document_utils, "extract_text_from_document", _EXTRACT_TEXT)
    record = _record(tmp_path)
    Path(record["path"]).unlink()
    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = object()
    reviewer.review([record], [])
    assert record["status"] == "skipped_unreadable"
    assert not record.get("review_failed") and not is_retryable(record)


def test_review_failure_memo_does_not_retain_document_frames(tmp_path):
    """Retry suppression stores data, never a traceback holding extracted source text."""
    record = _record(tmp_path)

    class Client(MeteredReviewClient):
        def respond(self, **kwargs):
            raise RuntimeError("private provider failure")

    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = Client()
    reviewer.review([record], [])
    (failure,) = reviewer._review_failures.values()
    assert not isinstance(failure, BaseException)
    assert reviewer.get_costs()["llm_calls"] == 1
    reviewer.review([record], [])
    assert reviewer.get_costs()["llm_calls"] == 1
    assert record["review_failed"]


def test_cache_miss_extracts_source_text_only_once_and_does_not_memoize_unused_grades(
    tmp_path, monkeypatch
):
    record = _record(tmp_path)
    extracted = []
    extract = document_utils.extract_text_from_document

    def extract_text(path):
        extracted.append(path)
        return extract(path)

    monkeypatch.setattr(document_utils, "extract_text_from_document", extract_text)

    class Client(MeteredReviewClient):
        def respond(self, **kwargs):
            return {"data": _REPLY}

    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = Client()
    reviewer.review([record], [])
    assert record["review_selected"]
    assert extracted == [Path(record["path"])]
    assert reviewer._grade_memo == {}


@pytest.mark.parametrize(
    "field,value",
    [
        ("scope", {"value": "claim", "quote": "source", "extra": True}),
        ("scope", {"value": " ", "quote": "source"}),
        ("claim_kind", {"value": 3, "quote": "source"}),
        ("source_date", {"value": "2024", "quote": " ", "precision": "year"}),
        ("coverage", {"known": {"quote": "source", "extra": True}}),
        ("coverage", {"known": {"quote": " "}}),
    ],
)
def test_evidence_schema_and_semantic_checks_stay_strict(field, value):
    reviewer = DocumentReviewer(document_description="records", coverage={"known": "need"})
    evidence = {**_EVIDENCE, field: value}
    assert not reviewer._valid_evidence(evidence, primary=True)


def test_configured_context_window_refuses_a_review_before_sending(tmp_path, monkeypatch):
    """The run's windows reach the real review client: refused unsent, retryable, usage known."""
    from psweep.discovery.engine import DiscoveryEngine

    record = _record(tmp_path)
    sent = []
    monkeypatch.setattr(
        "psweep.extraction.llm_client.completion", lambda **params: sent.append(params)
    )
    _, _, costs = DiscoveryEngine()._run_document_review(
        [record],
        {"document_description": "records"},
        [],
        tmp_path / "cache",
        context_windows={"fixture": 1},
    )
    assert sent == []
    assert record["review_error"] == (
        "LLM grade call failed: context_window_exceeded (RequestNotAdmittedError)"
    )
    assert record["review_retryable"] is True
    assert "review_usage_unknown" not in record
    assert costs["llm_calls"] == 0
