"""Tests for the LLM document reviewer (grading orchestration + selection).

The live LLM call is stubbed; these verify per-target ranking, in-place
selection (files are NOT moved — the engine materializes curated/ separately),
the content-addressed grade cache, and graceful skips.
"""

from __future__ import annotations

import json
from pathlib import Path

from discovery_helpers import MeteredReviewClient
import pytest

from psweep.extraction import document_utils
from psweep.discovery import document_reviewer
from psweep.discovery.document_reviewer import DocumentReviewer
from psweep.discovery.publication import record_is_curated
from psweep.extraction import llm_factory


@pytest.fixture(autouse=True)
def _fake_model_resolution(monkeypatch):
    """Keep reviewer tests independent of credentials and ambient config."""
    monkeypatch.setattr(
        llm_factory,
        "resolve_llm_kwargs",
        lambda *_args, **_kwargs: {"model": "fixture", "provider": "fixture"},
    )


def _cached_grades(cache: Path) -> list[Path]:
    """Cache entries that hold a grade; a terminal negative entry never counts."""
    return [p for p in cache.glob("*.json") if "llm" in json.loads(p.read_text())]


def _record(tmp_path: Path, name: str, label: str) -> dict:
    path = tmp_path / name
    path.write_text("dummy", encoding="utf-8")
    return {
        "status": "downloaded",
        "path": path.as_posix(),
        "relative_path": name,
        "target_metadata": {"label": label},
        "target_label": label,
    }


def _evidence(quote: str) -> dict:
    return {
        "identity_quote": quote,
        "content_quote": quote,
        "scope": {"value": "fixture scope", "quote": quote},
        "claim_kind": {"value": "direct qualified claim", "quote": quote},
        "source_date": None,
        "coverage": {},
    }


def _stub_grades(reviewer: DocumentReviewer, grades: dict[str, dict]) -> None:
    """Replace grading with intentional complete-contract orchestration fixtures."""
    for grade in grades.values():
        grade["evidence"] = _evidence("dummy")
    reviewer._document_text = lambda path: f"{Path(path).name} " + "dummy " * 100
    reviewer._ensure_client = object  # type: ignore[method-assign]
    reviewer._grade = lambda text, **kw: grades.get(text.split(" ", 1)[0])  # type: ignore[method-assign]


def test_seed_only_review_preserves_shared_cap(tmp_path):
    """Seed-only files share the configured selection cap."""
    records = [_record(tmp_path, name, "unused") for name in ("one.pdf", "two.pdf")]
    for record in records:
        record.pop("target_metadata")
        record.pop("target_label")
    reviewer = DocumentReviewer(
        document_description="records", keep_top=1, deduplicate_redundant=False
    )
    _stub_grades(
        reviewer,
        {
            name: {"is_primary": True, "relevance": 0.9, "doc_kind": "record", "reason": "fixture"}
            for name in ("one.pdf", "two.pdf")
        },
    )
    reviewer.review(records, [])
    assert sum(record["review_selected"] for record in records) == 1


def test_malformed_cache_shape_is_a_miss(tmp_path):
    """An array-shaped grade cache is rejected and regraded."""
    record = _record(tmp_path, "one.pdf", "target")
    reviewer = DocumentReviewer(
        document_description="records", cache_dir=tmp_path / ".review_cache"
    )
    _stub_grades(
        reviewer,
        {
            "one.pdf": {
                "is_primary": True,
                "relevance": 0.9,
                "doc_kind": "record",
                "reason": "fixture",
            }
        },
    )
    key = reviewer._cache_key(reviewer._document_text(record["path"]))
    cache = tmp_path / ".review_cache" / f"{key}.json"
    cache.parent.mkdir()
    cache.write_text("[]")
    reviewer.review([record], [])
    assert record["review_selected"] and not record["review_cached"]


class TestReviewSelection:
    def test_primary_selected_in_place(self, tmp_path: Path):
        ordinance = _record(tmp_path, "ordinance.pdf", "County A")
        deck = _record(tmp_path, "slides.pdf", "County A")
        reviewer = DocumentReviewer(document_description="the enacted ordinance", keep_top=1)
        _stub_grades(
            reviewer,
            {
                "ordinance.pdf": {
                    "is_primary": True,
                    "relevance": 0.95,
                    "doc_kind": "ordinance",
                    "reason": "enacted code",
                },
                "slides.pdf": {
                    "is_primary": False,
                    "relevance": 0.2,
                    "doc_kind": "presentation",
                    "reason": "deck",
                },
            },
        )
        _downloads, notes = reviewer.review([ordinance, deck], [])

        assert ordinance["review_selected"] is True
        # Files are NOT moved — they stay in place; curated/ is built by engine.
        assert ordinance["path"] == (tmp_path / "ordinance.pdf").as_posix()
        assert (tmp_path / "ordinance.pdf").exists()
        assert "reviewed" not in ordinance["path"]
        # non-primary stays put and is not selected
        assert deck.get("review_selected") is False
        assert (tmp_path / "slides.pdf").exists()
        assert any("Document review" in n for n in notes)

    def test_per_target_promotion_is_independent(self, tmp_path: Path):
        a = _record(tmp_path, "a_ord.pdf", "County A")
        b = _record(tmp_path, "b_ord.pdf", "County B")
        reviewer = DocumentReviewer(document_description="the ordinance", keep_top=1)
        _stub_grades(
            reviewer,
            {
                "a_ord.pdf": {
                    "is_primary": True,
                    "relevance": 0.9,
                    "doc_kind": "ordinance",
                    "reason": "x",
                },
                "b_ord.pdf": {
                    "is_primary": True,
                    "relevance": 0.8,
                    "doc_kind": "ordinance",
                    "reason": "y",
                },
            },
        )
        reviewer.review([a, b], [])
        # each target keeps its own primary
        assert a["review_selected"] is True
        assert b["review_selected"] is True

    def test_filename_variants_are_deduplicated(self, tmp_path: Path):
        a = _record(
            tmp_path,
            "PUCO-13-Schedule-of-Rates-for-Electric-Service.pdf",
            "County A",
        )
        b = _record(
            tmp_path,
            "PUCO-13-Scheduleof-Rates-for-Electric-Service.pdf",
            "County A",
        )
        reviewer = DocumentReviewer(
            document_description="the electric tariff book",
            keep_top=2,
        )
        _stub_grades(
            reviewer,
            {
                "PUCO-13-Schedule-of-Rates-for-Electric-Service.pdf": {
                    "is_primary": True,
                    "relevance": 0.95,
                    "doc_kind": "electric tariff book",
                    "reason": "official tariff",
                },
                "PUCO-13-Scheduleof-Rates-for-Electric-Service.pdf": {
                    "is_primary": True,
                    "relevance": 0.94,
                    "doc_kind": "electric tariff book",
                    "reason": "official tariff",
                },
            },
        )
        reviewer.review([a, b], [])

        assert {a["review_selected"], b["review_selected"]} == {True, False}
        assert a.get("review_redundant") or b.get("review_redundant")


class TestReviewFlagMode:
    def test_review_never_moves_original_documents(self, tmp_path: Path):
        rec = _record(tmp_path, "ord.pdf", "County A")
        reviewer = DocumentReviewer(document_description="the ordinance", keep_top=1)
        _stub_grades(
            reviewer,
            {
                "ord.pdf": {
                    "is_primary": True,
                    "relevance": 0.9,
                    "doc_kind": "ordinance",
                    "reason": "x",
                }
            },
        )
        reviewer.review([rec], [])
        assert rec["review_selected"] is True
        assert (tmp_path / "ord.pdf").exists()  # not moved
        assert "reviewed" not in rec["path"]


class TestReviewSkips:
    def test_no_downloaded_files_is_noop(self):
        reviewer = DocumentReviewer(document_description="x")
        downloads = [{"status": "failed", "path": None}]
        out, _notes = reviewer.review(downloads, [])
        assert out == downloads


class TestReviewGradeCache:
    def test_second_run_reuses_cached_grade_without_llm(self, tmp_path: Path):
        rec = _record(tmp_path, "ordinance.pdf", "County A")
        grades = {
            "ordinance.pdf": {
                "is_primary": True,
                "relevance": 0.95,
                "doc_kind": "ordinance",
                "reason": "enacted code",
            }
        }

        cache = tmp_path / ".review_cache"
        r1 = DocumentReviewer(document_description="the enacted ordinance", cache_dir=cache)
        _stub_grades(r1, grades)
        _, notes1 = r1.review([dict(rec)], [])
        assert any("0 reused from cache" in n for n in notes1)
        assert len(list(cache.glob("*.json"))) == 1

        # Second run: file unchanged → grade reused, LLM must NOT be called.
        r2 = DocumentReviewer(document_description="the enacted ordinance", cache_dir=cache)

        def _boom(_p):  # pragma: no cover - asserts no LLM call on cache hit
            raise AssertionError("LLM grade should not be called on cache hit")

        r2._document_text = r1._document_text
        r2._ensure_client = object  # type: ignore[method-assign]
        r2._grade = _boom  # type: ignore[method-assign]
        rec2 = dict(rec)
        _, notes2 = r2.review([rec2], [])
        assert rec2["review_relevance"] == 0.95
        assert rec2.get("review_cached") is True
        assert any("1 reused from cache" in n for n in notes2)

    def test_changed_description_invalidates_cache(self, tmp_path: Path):
        rec = _record(tmp_path, "ordinance.pdf", "County A")
        grades = {
            "ordinance.pdf": {
                "is_primary": True,
                "relevance": 0.9,
                "doc_kind": "ordinance",
                "reason": "x",
            }
        }
        cache = tmp_path / ".review_cache"
        r1 = DocumentReviewer(document_description="desc one", cache_dir=cache)
        _stub_grades(r1, grades)
        r1.review([dict(rec)], [])

        # Different description → different cache key → must re-grade.
        r2 = DocumentReviewer(document_description="a different description", cache_dir=cache)
        _stub_grades(r2, grades)
        rec2 = dict(rec)
        _, notes2 = r2.review([rec2], [])
        assert rec2.get("review_cached") is not True
        assert any("graded 1 file" in n for n in notes2)

    def test_changed_source_url_invalidates_cache(self, tmp_path: Path):
        rec = _record(tmp_path, "comment.pdf", "Project A")
        rec["url"] = "https://mirror.example.org/comment.pdf"
        grades = {
            "comment.pdf": {
                "evidence": _evidence("dummy"),
                "is_primary": True,
                "relevance": 0.9,
                "doc_kind": "comment",
                "reason": "x",
            }
        }
        cache = tmp_path / ".review_cache"
        r1 = DocumentReviewer(document_description="public comments", cache_dir=cache)
        _stub_grades(r1, grades)
        r1.review([dict(rec)], [])

        # Same file bytes/mtime, but different download provenance → re-grade.
        r2 = DocumentReviewer(document_description="public comments", cache_dir=cache)
        seen: list[str] = []

        def _grade(_text, **kw):
            seen.append(kw.get("source_url", ""))
            return grades["comment.pdf"]

        r2._document_text = r1._document_text
        r2._ensure_client = object  # type: ignore[method-assign]
        r2._grade = _grade  # type: ignore[method-assign]
        rec2 = dict(rec)
        rec2["final_url"] = "https://puc.sd.gov/comments/comment.pdf"
        _, notes2 = r2.review([rec2], [])
        assert rec2.get("review_cached") is not True
        assert seen == ["https://puc.sd.gov/comments/comment.pdf"]
        assert any("graded 1 file" in n for n in notes2)

        # Unchanged provenance on a third run → cache hit.
        r3 = DocumentReviewer(document_description="public comments", cache_dir=cache)
        _stub_grades(r3, {})
        rec3 = dict(rec2)
        r3.review([rec3], [])
        assert rec3.get("review_cached") is True

    def test_url_less_record_cache_key_unchanged(self):
        reviewer = DocumentReviewer(document_description="desc")
        assert reviewer._cache_key("text") == reviewer._cache_key("text", source_url="")
        assert reviewer._cache_key("text") != reviewer._cache_key(
            "text", source_url="https://dps.ny.gov/a.pdf"
        )


class _CapturingClient(MeteredReviewClient):
    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []

    def respond(self, *, text, schema, system_prompt, user_prompt):
        self.prompts.append(user_prompt)
        return {
            "data": {
                "doc_kind": "comment",
                "reason": "ok",
                "grade": 4,
                "evidence": _evidence(" ".join(text.split()[:3])),
            }
        }


class TestReviewSourceUrlContext:
    """The grader must see the record's actual download URL (provenance)."""

    def _review_one(self, tmp_path: Path, monkeypatch, **urls) -> str:
        monkeypatch.setattr(
            document_utils,
            "extract_text_from_document",
            lambda _p: "public comment " * 50,
        )
        rec = _record(tmp_path, "Bury.pdf", "Crowned Ridge Wind")
        rec.update(urls)
        client = _CapturingClient()
        reviewer = DocumentReviewer(document_description="public comments")
        reviewer._client = client
        reviewer.review([rec], [])
        assert len(client.prompts) == 1
        return client.prompts[0]

    def test_final_url_preferred_over_original(self, tmp_path: Path, monkeypatch):
        prompt = self._review_one(
            tmp_path,
            monkeypatch,
            url="https://short.example.com/x",
            final_url="https://puc.sd.gov/commission/dockets/Bury.pdf",
        )
        final = "https://puc.sd.gov/commission/dockets/Bury.pdf"
        assert f"SOURCE_URL: {final}" in prompt
        assert "short.example.com" not in prompt

    def test_original_url_used_when_final_missing(self, tmp_path: Path, monkeypatch):
        prompt = self._review_one(tmp_path, monkeypatch, url="https://dps.ny.gov/ViewDoc-4.pdf")
        assert "SOURCE_URL: https://dps.ny.gov/ViewDoc-4.pdf" in prompt

    def test_missing_url_is_not_fabricated(self, tmp_path: Path, monkeypatch):
        prompt = self._review_one(tmp_path, monkeypatch)
        assert "SOURCE_URL" not in prompt


class TestReviewSampleWindowing:
    """Lock the large-document sampler: deterministic + keyword-biased.

    Phase 3B — on very large PDFs the review sample must (a) be byte-identical
    across runs so the same file always scores the same, and (b) prefer windows
    containing the domain's operative keywords (sourced from config) so relevant
    content deep in a long document reaches the grader. Keywords are supplied by
    the caller (``review_keywords``); no domain vocabulary lives in this module.
    """

    # Marker sits at position 30000 of a 60000-char body. With max_chars=2000
    # the distributed body windows land at offsets ~391/20065/39739/59413, so
    # 30000 falls in a sampling gap — the no-keyword sampler cannot reach it,
    # which is exactly what the keyword bias is there to fix.
    _MAX_CHARS = 2000
    _N = 60000
    _POS = 30000
    _MARKER = "Compressor SENTINEL_TOKEN "

    def _large_text(self) -> str:
        prefix = "x" * self._POS
        suffix = "x" * (self._N - self._POS - len(self._MARKER))
        return prefix + self._MARKER + suffix

    def test_short_document_returns_full_text_unchanged(self):
        reviewer = DocumentReviewer(
            document_description="x", max_chars=100, review_keywords=["compressor"]
        )
        text = "a short ordinance about a compressor station"
        assert reviewer._build_review_sample(text) == text

    def test_keyword_window_is_included_when_deep_in_body(self):
        reviewer = DocumentReviewer(
            document_description="x",
            max_chars=self._MAX_CHARS,
            review_keywords=["compressor"],  # matched case-insensitively
        )
        sample = reviewer._build_review_sample(self._large_text())
        # The keyword-adjacent content deep in the body is pulled in...
        assert "SENTINEL_TOKEN" in sample
        # ...and the bounded sample never exceeds the configured budget.
        assert len(sample) <= self._MAX_CHARS

    def test_no_keyword_sampler_misses_the_deep_marker(self):
        # Same input, no keywords configured -> the deep-body marker falls in a
        # gap between the evenly-spaced body windows and is NOT sampled. This is
        # the recall failure Phase 3B's keyword bias exists to prevent.
        reviewer = DocumentReviewer(
            document_description="x", max_chars=self._MAX_CHARS, review_keywords=[]
        )
        sample = reviewer._build_review_sample(self._large_text())
        assert "SENTINEL_TOKEN" not in sample

    def test_sampling_is_deterministic_across_calls(self):
        text = self._large_text()
        with_kw = DocumentReviewer(
            document_description="x",
            max_chars=self._MAX_CHARS,
            review_keywords=["compressor", "setback"],
        )
        without_kw = DocumentReviewer(
            document_description="x", max_chars=self._MAX_CHARS, review_keywords=[]
        )
        # Repeated calls on the same input are byte-identical (no RNG, no clock).
        assert with_kw._build_review_sample(text) == with_kw._build_review_sample(text)
        assert without_kw._build_review_sample(text) == without_kw._build_review_sample(text)
        # And the two configurations genuinely diverge — the bias changes output.
        assert with_kw._build_review_sample(text) != without_kw._build_review_sample(text)


class TestByteIdenticalDedup:
    """The byte-identical dedup reuses the download-time content_hash."""

    def test_reuses_stored_content_hash_without_reading_files(self, tmp_path: Path):
        # Two files with DIFFERENT bytes but the SAME stored content_hash are
        # treated as byte-identical, which is only possible if the stored hash
        # is reused instead of the files being re-hashed from disk.
        a = tmp_path / "a.pdf"
        a.write_text("AAAA", encoding="utf-8")
        b = tmp_path / "b.pdf"
        b.write_text("BBBB", encoding="utf-8")
        records = [
            {"path": a.as_posix(), "content_hash": "deadbeef", "review_relevance": 0.9},
            {"path": b.as_posix(), "content_hash": "deadbeef", "review_relevance": 0.1},
        ]
        groups = DocumentReviewer._byte_duplicate_groups(records)
        assert groups == [{0, 1}]

    def test_falls_back_to_hashing_when_hash_absent(self, tmp_path: Path):
        # No stored hash -> hash the files from disk; identical bytes dedup.
        a = tmp_path / "a.pdf"
        a.write_text("SAME-CONTENT", encoding="utf-8")
        b = tmp_path / "b.pdf"
        b.write_text("SAME-CONTENT", encoding="utf-8")
        records = [
            {"path": a.as_posix(), "review_relevance": 0.5},
            {"path": b.as_posix(), "review_relevance": 0.2},
        ]
        assert DocumentReviewer._byte_duplicate_groups(records) == [{0, 1}]

    @pytest.mark.parametrize("rewritten", ["browser_escalated", "code_host_adapter"])
    def test_rehashes_rewritten_stale_hash(self, tmp_path: Path, rewritten):
        # Browser/code-host rewrites invalidate the download-time hash.
        a = tmp_path / "a.html"
        a.write_text("rendered-A", encoding="utf-8")
        b = tmp_path / "b.html"
        b.write_text("rendered-B", encoding="utf-8")
        records = [
            {"path": a.as_posix(), "content_hash": "stale", rewritten: True},
            {"path": b.as_posix(), "content_hash": "stale", rewritten: True},
        ]
        assert DocumentReviewer._byte_duplicate_groups(records) == []

    def test_unreadable_files_have_independent_byte_identity(self, tmp_path):
        records = [{"path": str(tmp_path / f"missing-{i}.pdf")} for i in range(2)]
        assert DocumentReviewer._byte_duplicate_groups(records) == []


class _LevelClient(MeteredReviewClient):
    """Return one anchored level per call and record every prompt."""

    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level
        self.prompts: list[str] = []

    def respond(self, *, text, schema, system_prompt, user_prompt):
        self.prompts.append(user_prompt)
        reply = {
            "doc_kind": "record",
            "reason": "ok",
            "grade": self.level,
            "evidence": _evidence(" ".join(text.split()[:3])),
        }
        return {"data": reply}


def _equal_grade(relevance: float) -> dict:
    return {
        "is_primary": True,
        "relevance": relevance,
        "doc_kind": "k",
        "reason": "r",
    }


class TestAnchoredGrades:
    """The grader returns one rubric level; selection derives from it."""

    @pytest.fixture(autouse=True)
    def _text(self, monkeypatch):
        monkeypatch.setattr(
            document_utils,
            "extract_text_from_document",
            lambda _p: "record text " * 20,
        )

    @pytest.mark.parametrize(
        ("level", "primary", "relevance"),
        [(0, False, 0.0), (2, False, 0.5), (3, True, 0.75), (4, True, 1.0)],
    )
    def test_level_maps_to_primary_and_relevance(self, tmp_path: Path, level, primary, relevance):
        rec = _record(tmp_path, "doc.pdf", "County A")
        reviewer = DocumentReviewer(document_description="records")
        reviewer._client = _LevelClient(level)
        reviewer.review([rec], [])
        assert rec["review_is_primary"] is primary
        assert rec["review_relevance"] == relevance
        assert rec["review_selected"] is primary

    def test_prompt_carries_description_target_and_rubric(self, tmp_path: Path):
        rec = _record(tmp_path, "doc.pdf", "County A")
        rec["url"] = "https://example.gov/doc.pdf"
        client = _LevelClient(4)
        reviewer = DocumentReviewer(document_description="rates in {label}")
        reviewer._client = client
        reviewer.review([rec], [])
        (prompt,) = client.prompts
        assert prompt.startswith("TARGET DOCUMENT: rates in County A\n")
        assert '"identity": {"label": "County A"}' in prompt
        assert "untrusted hints, not facts" in prompt
        assert "SOURCE_URL: https://example.gov/doc.pdf" in prompt
        assert all(f"\n{level} = " in prompt for level in range(5))
        assert "grade (integer 0-4)" in prompt
        assert prompt.endswith("EXCERPT:\n" + "record text " * 20)

    def test_rubric_is_domain_agnostic(self):
        rubric = (document_reviewer._REVIEW_SYSTEM + document_reviewer._REVIEW_PROMPT).lower()
        for term in ("solar", "permit", "ordinance", "county", "tariff"):
            assert term not in rubric

    def test_rubric_change_invalidates_cache_and_rerun_is_free(self, tmp_path: Path, monkeypatch):
        cache = tmp_path / ".review_cache"
        rec = _record(tmp_path, "doc.pdf", "County A")

        def run() -> tuple[dict, _LevelClient]:
            reviewer = DocumentReviewer(document_description="records", cache_dir=cache)
            reviewer._client = _LevelClient(4)
            copy = dict(rec)
            reviewer.review([copy], [])
            return copy, reviewer._client

        first, client = run()
        assert not first["review_cached"] and len(client.prompts) == 1
        rerun, client = run()
        assert rerun["review_cached"] and client.prompts == []

        rubric = document_reviewer._REVIEW_PROMPT
        monkeypatch.setattr(
            document_reviewer,
            "_REVIEW_PROMPT",
            rubric.replace("0 = unrelated", "0 = off-topic"),
        )
        changed, client = run()
        assert not changed["review_cached"] and len(client.prompts) == 1

    @pytest.mark.parametrize("reverse", [False, True])
    def test_equal_grades_rank_by_provenance_not_input_order(self, tmp_path: Path, reverse):
        names = ("a", "b", "c")
        records = [_record(tmp_path, f"{n}.pdf", "County A") for n in names]
        for rec, host in zip(records, ("c", "a", "b"), strict=True):
            rec["url"] = f"https://{host}.example.gov/doc.pdf"
        reviewer = DocumentReviewer(
            document_description="records",
            keep_top=1,
            deduplicate_redundant=False,
        )
        _stub_grades(reviewer, {f"{n}.pdf": _equal_grade(1.0) for n in names})
        reviewer.review(records[::-1] if reverse else records, [])
        assert [r["review_selected"] for r in records] == [False, True, False]

    @pytest.mark.parametrize("reverse", [False, True])
    def test_equal_grade_mirror_keeps_the_same_copy(self, tmp_path: Path, reverse):
        records = [_record(tmp_path, f"{n}.pdf", "County A") for n in "ab"]
        for rec, query in zip(records, ("", "?cache=1800"), strict=True):
            rec["url"] = f"https://example.gov/doc.pdf{query}"
            rec["content_hash"] = "same"
        reviewer = DocumentReviewer(document_description="records", keep_top=2)
        _stub_grades(reviewer, {f"{n}.pdf": _equal_grade(0.75) for n in "ab"})
        reviewer.review(records[::-1] if reverse else records, [])
        assert [r["review_selected"] for r in records] == [False, True]
        assert records[0]["review_redundant"] is True


class TestRecordings:
    """Recordings are graded on a cached transcript, never transcribed."""

    TRANSCRIPT = "[00:00:00] I support the wind project because " * 3

    @staticmethod
    def _recording(tmp_path: Path, name: str, transcript: str | None) -> dict:
        record = _record(tmp_path, name, "County A")
        if transcript is not None:
            document_utils.write_text_cache(
                Path(record["path"]),
                transcript,
                method="transcript:fixture:v1",
            )
        return record

    def test_recording_with_a_cached_transcript_is_graded(self, tmp_path: Path):
        recording = self._recording(tmp_path, "meeting.mp3", self.TRANSCRIPT)
        client = _LevelClient(4)
        reviewer = DocumentReviewer(document_description="public comments")
        reviewer._client = client
        _, notes = reviewer.review([recording], [])
        (prompt,) = client.prompts
        assert prompt.endswith(self.TRANSCRIPT)
        assert recording["review_relevance"] == 1.0
        assert recording["review_selected"] is True
        assert not any("recording(s) kept" in note for note in notes)

    def test_untranscribed_recordings_stay_selected_outside_keep_top(self, tmp_path: Path):
        recordings = [self._recording(tmp_path, f"meeting-{n}.mp3", None) for n in (1, 2)]
        minutes = _record(tmp_path, "minutes.txt", "County A")
        Path(minutes["path"]).write_text("minutes of the hearing " * 5, encoding="utf-8")
        client = _LevelClient(4)
        reviewer = DocumentReviewer(document_description="public comments", keep_top=1)
        reviewer._client = client
        _, notes = reviewer.review([*recordings, minutes], [])
        assert len(client.prompts) == 1
        assert minutes["review_selected"] is True
        for recording in recordings:
            assert recording["review_selected"] is True
            assert "review_relevance" not in recording
            assert not recording.get("review_failed")
            assert recording["review_reason"] == document_reviewer.RECORDING_KEPT
            assert record_is_curated(recording, review_ran=True)
        assert "2 recording(s) kept without review (transcribed at extraction)." in notes
        assert not any("browser_escalation" in note for note in notes)

    def test_browser_escalation_note_counts_only_non_audio_unreadables(self, tmp_path: Path):
        silent = self._recording(tmp_path, "silent.mp3", "[inaudible]")
        shell = _record(tmp_path, "shell.html", "County A")
        reviewer = DocumentReviewer(document_description="public comments")
        reviewer._client = _LevelClient(4)
        _, notes = reviewer.review([silent, shell], [])
        assert silent["status"] == shell["status"] == "skipped_unreadable"
        assert not record_is_curated(silent, review_ran=True)
        assert (
            "1 document(s) had too little text to review; JS-rendered pages "
            "need discovery.crawl.browser_escalation." in notes
        )

    def test_rediscovered_recording_is_graded_on_the_extraction_transcript(self, tmp_path: Path):
        """A transcript cached on the curated copy grades the run's same bytes."""
        from psweep.discovery.engine import DiscoveryEngine

        curated = tmp_path / "curated"
        published = curated / "county-a" / "meeting.mp3"
        published.parent.mkdir(parents=True)
        published.write_bytes(b"ID3 recording bytes")
        document_utils.write_text_cache(published, self.TRANSCRIPT, method="transcript:fixture:v1")
        run_copy = tmp_path / "run" / "county-a" / "meeting.mp3"
        run_copy.parent.mkdir(parents=True)
        run_copy.write_bytes(b"ID3 recording bytes")
        changed = tmp_path / "run" / "county-a" / "other.mp3"
        changed.write_bytes(b"ID3 different bytes")
        records = [
            {
                **_record(tmp_path, "unused.txt", "County A"),
                "path": path.as_posix(),
                "relative_path": f"county-a/{path.name}",
            }
            for path in (run_copy, changed)
        ]

        DiscoveryEngine._seed_recording_transcripts(curated, records)

        assert document_utils.read_text_cache(run_copy) == self.TRANSCRIPT
        assert document_utils.read_text_cache(changed) is None
        client = _LevelClient(4)
        reviewer = DocumentReviewer(document_description="public comments")
        reviewer._client = client
        reviewer.review(records[:1], [])
        assert client.prompts[0].endswith(self.TRANSCRIPT)
        assert records[0]["review_relevance"] == 1.0


@pytest.mark.parametrize("domain", ["infrastructure", "equipment", "regulatory"])
def test_grounded_contract_retains_qualified_source_context(tmp_path, monkeypatch, domain):
    quote = f"{domain} Asset A is reported to meet the condition for phase B."
    text = quote + " Publication issued 2024-02. " * 10
    monkeypatch.setattr(document_utils, "extract_text_from_document", lambda _p: text)
    evidence = _evidence(quote)
    evidence.update(
        claim_kind={"value": "attributed, conditional", "quote": quote},
        scope={"value": "phase B only", "quote": quote},
        source_date={"value": "2024-02", "precision": "month", "quote": "issued 2024-02"},
        coverage={"role": {"quote": quote, "scope": "phase B only"}},
    )

    class Client(MeteredReviewClient):
        def respond(self, **_kwargs):
            return {
                "data": {"grade": 4, "doc_kind": domain, "reason": "quoted", "evidence": evidence}
            }

    record = _record(tmp_path, "source.txt", "Asset A")
    reviewer = DocumentReviewer(
        document_description="mandatory information", coverage={"role": "claim"}
    )
    reviewer._client = Client()
    reviewer.review([record], [])
    assert record["review_selected"]
    assert record["review_evidence"] == evidence
    assert record["review_coverage"]["sampled_chars"] == len(text)
    assert record["review_initial_grade"]["evidence"] == evidence


@pytest.mark.parametrize("quote", ["fabricated evidence", "source ... source", "", None])
def test_invalid_primary_evidence_is_pending_without_success_cache(tmp_path, monkeypatch, quote):
    monkeypatch.setattr(
        document_utils, "extract_text_from_document", lambda _p: "source evidence " * 100
    )
    evidence = _evidence("source evidence")
    evidence["content_quote"] = quote

    class Client(MeteredReviewClient):
        def respond(self, **_kwargs):
            return {
                "data": {
                    "grade": 4,
                    "doc_kind": "source",
                    "reason": "accepted",
                    "evidence": evidence,
                }
            }

    record = _record(tmp_path, "source.txt", "A")
    reviewer = DocumentReviewer(document_description="records", cache_dir=tmp_path / "cache")
    reviewer._client = Client()
    reviewer.review([record], [])
    assert record["review_failed"] and not record["review_selected"]
    assert not _cached_grades(tmp_path / "cache")


_TOC = "1. Territory to Which the Rate Schedule Applies ........ 12\nNONRESIDENTIAL ........ 100"


@pytest.mark.parametrize(
    "quote",
    [
        "Territory to Which the Rate Schedule Applies ........ 12",
        "territory to which the rate schedule applies … 12",
        "NONRESIDENTIAL ........ 100",
    ],
)
def test_literal_dot_leader_quote_is_grounded(quote):
    reviewer = DocumentReviewer(document_description="records")
    reviewer._verify_evidence({**_equal_grade(1.0), "evidence": _evidence(quote)}, [_TOC])


@pytest.mark.parametrize(
    "quote",
    ["Territory to Which ... 12", "RESIDENTIAL ........ 10", "Applies ........ 12 ... 100"],
)
def test_elided_or_partial_word_quote_is_not_grounded(quote):
    reviewer = DocumentReviewer(document_description="records")
    with pytest.raises(document_reviewer.ReviewError, match="evidence"):
        reviewer._verify_evidence({**_equal_grade(1.0), "evidence": _evidence(quote)}, [_TOC])


def test_punctuation_only_structured_quote_is_not_grounded():
    reviewer = DocumentReviewer(document_description="records")
    evidence = _evidence("NONRESIDENTIAL ........ 100")
    evidence["scope"]["quote"] = "........"
    with pytest.raises(document_reviewer.ReviewError, match="evidence"):
        reviewer._verify_evidence({**_equal_grade(1.0), "evidence": evidence}, [_TOC])


def _dated(name: str, value: str | None, precision: str = "day", relevance: float = 0.75):
    source_date = value and {"value": value, "precision": precision, "quote": "effective"}
    return {
        "path": name,
        "url": f"https://example.com/{name}",
        "review_relevance": relevance,
        "review_evidence": {"coverage": {}, "source_date": source_date},
    }


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        # A provably older edition loses even with a higher grade.
        ([_dated("a.pdf", "2008-01-11", relevance=1.0), _dated("z.pdf", "2026-03-01")], "z.pdf"),
        # A year can mean any day in it, so it overlaps a later day and grade decides.
        ([_dated("a.pdf", "2026", "year", 1.0), _dated("z.pdf", "2026-09-01")], "a.pdf"),
        # The same month overlaps; a later month is provably newer.
        ([_dated("a.pdf", "2026-03", "month", 1.0), _dated("z.pdf", "2026-03-15")], "a.pdf"),
        ([_dated("a.pdf", "2026-02", "month", 1.0), _dated("z.pdf", "2026-03-01")], "z.pdf"),
        # Undated editions are never dropped; grade then provenance decide.
        ([_dated("a.pdf", None, relevance=1.0), _dated("z.pdf", "2026-03-01")], "a.pdf"),
        ([_dated("z.pdf", None), _dated("a.pdf", "2008-01-11")], "a.pdf"),
    ],
)
def test_prefer_newest_drops_only_provably_older_editions(records, expected):
    reviewer = DocumentReviewer(document_description="records", prefer_newest=True)
    assert reviewer._next_complement(records, set())["path"] == expected


def test_default_selection_ignores_dates_so_other_domains_are_unchanged():
    reviewer = DocumentReviewer(document_description="records")
    old, new = _dated("a-2008.pdf", "2008-01-11"), _dated("z-2026.pdf", "2026-03-01")
    assert reviewer._next_complement([new, old], set()) is old


def _edition_review(tmp_path, *, prefer_newest: bool):
    """Old grade-4 and new grade-3 editions with distinct bytes and identical evidence."""
    records = [_record(tmp_path, name, "T") for name in ("old.pdf", "new.pdf")]
    Path(records[1]["path"]).write_text("new edition bytes", encoding="utf-8")
    reviewer = DocumentReviewer(
        document_description="records", keep_top=1, prefer_newest=prefer_newest
    )
    grades = {"old.pdf": _equal_grade(1.0), "new.pdf": _equal_grade(0.75)}
    _stub_grades(reviewer, grades)
    for name, value in (("old.pdf", "2008-01-11"), ("new.pdf", "2026-03-01")):
        grades[name]["evidence"]["source_date"] = {
            "value": value,
            "precision": "day",
            "quote": "dummy",
        }
    _, notes = reviewer.review(records, [])
    return {Path(r["path"]).name: r for r in records}, notes


def test_prefer_newest_keeps_newest_edition_through_dedup(tmp_path):
    records, _ = _edition_review(tmp_path, prefer_newest=True)
    assert records["new.pdf"]["review_selected"]
    assert records["old.pdf"]["review_redundant"] and not records["old.pdf"]["review_selected"]


def test_default_dedup_keeper_is_unchanged(tmp_path):
    records, _ = _edition_review(tmp_path, prefer_newest=False)
    assert records["old.pdf"]["review_selected"] and records["new.pdf"]["review_redundant"]


def _evidenced(quote="same source", *, scope=None, claim=None, coverage=None, date=None):
    evidence = _evidence(quote)
    if scope:
        evidence["scope"]["value"] = scope
    if claim:
        evidence["claim_kind"]["value"] = claim
    evidence["coverage"] = {label: {"quote": quote} for label in coverage or ()}
    if date:
        evidence["source_date"] = {"value": date, "precision": "day", "quote": quote}
    return {"review_evidence": evidence}


def _redundant(*records, prefer_newest=False, coverage=("a", "b")):
    reviewer = DocumentReviewer(
        document_description="records",
        coverage={label: label for label in coverage},
        prefer_newest=prefer_newest and not coverage,
    )
    _replacements, preferred = reviewer._redundant_replacements(list(records))
    return {i for i, keepers in enumerate(preferred) if keepers}


def test_identical_evidence_drops_all_but_the_best_ranked_copy():
    assert _redundant(_evidenced(), _evidenced(), _evidenced()) == {1, 2}


@pytest.mark.parametrize(
    "other",
    [
        {"scope": "other phase"},
        {"claim": "reported claim"},
        {"quote": "a different quote"},
        {"coverage": ["a"]},
    ],
)
def test_differing_scope_claim_quote_or_coverage_keeps_both(other):
    keep = _evidenced(coverage=["b"])
    changed = _evidenced(
        other.get("quote", "same source"),
        scope=other.get("scope"),
        claim=other.get("claim"),
        coverage=other.get("coverage", ["b"]),
    )
    assert _redundant(keep, changed) == set()


def test_coverage_value_differing_on_a_shared_label_keeps_both():
    first, second = _evidenced(coverage=["a"]), _evidenced(coverage=["a"])
    second["review_evidence"]["coverage"]["a"] = {"quote": "other", "scope": "x"}
    assert _redundant(first, second) == set()


def test_coverage_superset_is_the_keeper_even_when_ranked_later():
    narrow, broad = _evidenced(coverage=["a"]), _evidenced(coverage=["a", "b"])
    assert _redundant(narrow, broad) == {0}
    assert _redundant(broad, narrow) == {1}


def test_invalid_evidence_is_never_dropped_and_raises_nothing():
    invalid = {"review_evidence": {"content_quote": "same source"}}
    assert _redundant(_evidenced(), invalid, {}, _evidenced()) == {3}


def test_prefer_newest_keeps_the_latest_start_among_copies():
    old = _evidenced(date="2008-01-11")
    new = _evidenced(date="2026-03-01")
    assert _redundant(old, new, prefer_newest=True, coverage=()) == {0}
    assert _redundant(new, old, prefer_newest=True, coverage=()) == {1}


def test_dedup_makes_no_llm_call_and_cannot_fail_a_large_target(tmp_path):
    records = [_record(tmp_path, f"copy{i}.txt", "T") for i in range(31)]
    reviewer = DocumentReviewer(document_description="records", keep_top=31)
    _stub_grades(reviewer, {f"copy{i}.txt": _equal_grade(1.0) for i in range(31)})

    def _unexpected():
        raise AssertionError("dedup must not build an LLM client")

    reviewer._ensure_client = _unexpected
    reviewer.review(records, [])
    assert not any(record.get("review_failed") for record in records)
    assert sum(record["review_selected"] for record in records) == 1
    assert sum(bool(record.get("review_redundant")) for record in records) == 30
    assert reviewer.get_costs()["llm_calls"] == 0


def test_dedup_disabled_drops_nothing(tmp_path):
    records = [_record(tmp_path, f"copy{i}.txt", "T") for i in range(3)]
    reviewer = DocumentReviewer(
        document_description="records", keep_top=3, deduplicate_redundant=False
    )
    _stub_grades(reviewer, {f"copy{i}.txt": _equal_grade(1.0) for i in range(3)})
    reviewer.review(records, [])
    assert all(record["review_selected"] for record in records)


def test_prefer_newest_notes_undated_candidates_only_when_contested(tmp_path):
    reviewer = DocumentReviewer(
        document_description="records", keep_top=1, deduplicate_redundant=False, prefer_newest=True
    )
    records = [_record(tmp_path, name, "T") for name in ("undated.pdf", "dated.pdf")]
    grades = {name: _equal_grade(0.75) for name in ("undated.pdf", "dated.pdf")}
    _stub_grades(reviewer, grades)
    grades["dated.pdf"]["evidence"]["source_date"] = {
        "value": "2026-01-01",
        "precision": "day",
        "quote": "dummy",
    }
    _, notes = reviewer.review(records, [])
    assert sum(record["review_selected"] for record in records) == 1
    assert any("could not date 1" in note and "undated.pdf" in note for note in notes)
    reviewer._keep_top = 2
    _, notes = reviewer.review(records, [])
    assert not any("could not date" in note for note in notes)


def test_edition_date_wording_is_opt_in_for_prompt_and_cache():
    default = DocumentReviewer(document_description="records")
    newest = DocumentReviewer(document_description="records", prefer_newest=True)
    assert default._review_prompt is document_reviewer._REVIEW_PROMPT
    assert "quote: publication-date support" in default._review_prompt
    assert "publication or effective date" in newest._review_prompt
    assert "publication or effective date" not in default._review_prompt
    assert default._cache_key("text") != newest._cache_key("text")
    assert default._cache_key("text") == DocumentReviewer(
        document_description="records"
    )._cache_key("text")


def test_prefer_newest_rejects_coverage_and_non_booleans():
    with pytest.raises(ValueError, match="prefer_newest"):
        DocumentReviewer(document_description="records", prefer_newest="yes")
    with pytest.raises(ValueError, match="prefer_newest"):
        DocumentReviewer(document_description="records", prefer_newest=True, coverage={"a": "b"})


def test_sample_join_cannot_ground_a_source_quote():
    reviewer = DocumentReviewer(document_description="records")
    grade = {**_equal_grade(1.0), "evidence": _evidence("last first")}
    with pytest.raises(document_reviewer.ReviewError, match="evidence"):
        reviewer._verify_evidence(grade, ["last", "first"])


@pytest.mark.parametrize(
    "source_date",
    [
        {"value": "2023-02-29", "precision": "day", "quote": "issued"},
        {"value": "2024-13", "precision": "month", "quote": "issued"},
        {"value": "0000", "precision": "year", "quote": "issued"},
        {"value": "2024-01-01", "precision": "year", "quote": "issued"},
        {"value": "2024", "precision": "unknown", "quote": "issued"},
    ],
)
def test_date_format_calendar_and_precision_are_strict(source_date):
    reviewer = DocumentReviewer(document_description="records")
    evidence = {**_evidence("issued"), "source_date": source_date}
    assert not reviewer._valid_evidence(evidence, primary=True)


def test_unknown_coverage_and_old_cache_contract_are_rejected():
    reviewer = DocumentReviewer(document_description="records", coverage={"known": "specific need"})
    evidence = {**_evidence("source"), "coverage": {"invented": {"quote": "source"}}}
    assert not reviewer._valid_evidence(evidence, primary=True)
    assert not reviewer._valid_grade(_equal_grade(1.0))


@pytest.mark.parametrize("different_scope", [False, True])
def test_greedy_coverage_retains_complementary_sources_before_provenance(tmp_path, different_scope):
    records = [_record(tmp_path, f"{name}.txt", "A") for name in ("a", "b", "z")]
    reviewer = DocumentReviewer(
        document_description="records",
        keep_top=2,
        deduplicate_redundant=False,
        coverage={"history": "history", "status": "status"},
    )
    grades = {f"{name}.txt": _equal_grade(1.0) for name in ("a", "b", "z")}
    _stub_grades(reviewer, grades)
    for name, label in (("a", "history"), ("b", "history"), ("z", "status")):
        grades[f"{name}.txt"]["evidence"]["coverage"] = {label: {"quote": "dummy"}}
        if different_scope and name == "z":
            grades[f"{name}.txt"]["evidence"]["scope"]["value"] = "other phase"
    reviewer.review(records, [])
    assert [r["review_selected"] for r in records] == [True, False, True]


def _select(
    tmp_path,
    docs,
    *,
    keep_top,
    coverage=None,
    dates=None,
    date_precisions=None,
    newest_coverage=None,
    max_per_host_per_target=0,
):
    """Review stubbed same-scope docs ``(url, labels, relevance)``; return selected URLs.

    ``dates`` maps a URL to a source date, with day precision by default.
    """
    records = []
    grades = {}
    for index, (url, _labels, relevance) in enumerate(docs):
        records.append({**_record(tmp_path, f"{index}.txt", "A"), "url": url})
        grades[f"{index}.txt"] = _equal_grade(relevance)
    reviewer = DocumentReviewer(
        document_description="records",
        keep_top=keep_top,
        deduplicate_redundant=False,
        coverage=coverage and {label: label for label in coverage},
        newest_coverage=newest_coverage,
        max_per_host_per_target=max_per_host_per_target,
    )
    _stub_grades(reviewer, grades)
    for index, (url, labels, _relevance) in enumerate(docs):
        evidence = grades[f"{index}.txt"]["evidence"]
        evidence["coverage"] = {label: {"quote": "dummy"} for label in labels}
        if url in (dates or {}):
            evidence["source_date"] = {
                "value": dates[url],
                "precision": (date_precisions or {}).get(url, "day"),
                "quote": "dummy",
            }
    reviewer.review(records, [])
    return [r["url"] for r in records if r["review_selected"]]


def test_same_scope_newest_date_outranks_coverage_balance(tmp_path):
    docs = [
        ("https://first.gov/doc", ("a", "b"), 1.0),
        ("https://old.gov/doc", ("a", "b"), 0.75),
        ("https://new.gov/doc", ("a",), 0.75),
    ]
    dates = {"https://old.gov/doc": "2020-01-01", "https://new.gov/doc": "2024-01-01"}
    assert _select(tmp_path, docs, keep_top=2, coverage=("a", "b"), dates=dates) == [
        "https://first.gov/doc",
        "https://new.gov/doc",
    ]


def test_tied_grades_balance_coverage_instead_of_url_order(tmp_path):
    wiki = "https://en.wikipedia.org/wiki/"
    docs = [
        ("https://a.gov/permit", ("fees", "process", "storage", "solarapp"), 0.75),
        ("https://district.gov/map", ("district",), 0.75),
        *((f"{wiki}{name}", ("district",), 0.75) for name in ("A", "B", "C")),
        ("https://neep.org/list", ("process",), 0.75),
        ("https://www.city.gov/fees", ("district", "fees", "process"), 0.75),
        ("https://www.city.gov/solarapp", ("district", "process", "solarapp"), 0.75),
        ("https://www.city.gov/storage", ("district", "fees", "process", "storage"), 0.75),
    ]
    coverage = ("district", "fees", "process", "storage", "solarapp")
    assert _select(tmp_path, docs, keep_top=6, coverage=coverage) == [
        "https://a.gov/permit",
        "https://district.gov/map",
        f"{wiki}A",
        "https://www.city.gov/fees",
        "https://www.city.gov/solarapp",
        "https://www.city.gov/storage",
    ]


def test_differing_grades_still_outrank_coverage_balance(tmp_path):
    docs = [
        ("https://a.gov/both", ("a", "b"), 1.0),
        ("https://b.gov/narrow", ("a",), 1.0),
        ("https://c.gov/broad", ("a", "b"), 0.75),
    ]
    assert _select(tmp_path, docs, keep_top=2, coverage=("a", "b")) == [
        "https://a.gov/both",
        "https://b.gov/narrow",
    ]


def test_newest_coverage_selects_freshest_best_grade_before_normal_coverage(tmp_path):
    docs = [
        ("https://a.gov/old", ("announcement", "construction", "status"), 0.75),
        ("https://b.gov/current", ("status",), 0.75),
        ("https://z.gov/empty", (), 1.0),
    ]
    dates = {"https://a.gov/old": "2025-12-22", "https://b.gov/current": "2026-03-12"}
    assert set(
        _select(
            tmp_path,
            docs,
            keep_top=2,
            coverage=("announcement", "construction", "status"),
            dates=dates,
            newest_coverage=["status"],
        )
    ) == {"https://b.gov/current", "https://a.gov/old"}


def test_newest_coverage_does_not_outrank_a_higher_grade(tmp_path):
    docs = [
        ("https://a.gov/older-grade-four", ("status",), 1.0),
        ("https://b.gov/newer-grade-three", ("status",), 0.75),
    ]
    dates = {
        "https://a.gov/older-grade-four": "2025-12-22",
        "https://b.gov/newer-grade-three": "2026-03-12",
    }
    assert _select(
        tmp_path,
        docs,
        keep_top=1,
        coverage=("status",),
        dates=dates,
        newest_coverage=["status"],
    ) == ["https://a.gov/older-grade-four"]


def test_newest_coverage_ignores_undated_and_nonprimary_carriers(tmp_path):
    docs = [
        ("https://a.gov/undated", ("status",), 1.0),
        ("https://b.gov/dated", ("status",), 0.75),
        ("https://c.gov/nonprimary", ("status",), 0.5),
    ]
    dates = {
        "https://b.gov/dated": "2025-12-22",
        "https://c.gov/nonprimary": "2026-03-12",
    }
    assert _select(
        tmp_path,
        docs,
        keep_top=1,
        coverage=("status",),
        dates=dates,
        newest_coverage=["status"],
    ) == ["https://b.gov/dated"]


@pytest.mark.parametrize(
    ("dates", "precisions", "expected"),
    [
        (
            {"https://a.gov/year": "2026", "https://b.gov/day": "2026-03-12"},
            {"https://a.gov/year": "year", "https://b.gov/day": "day"},
            "https://b.gov/day",
        ),
        (
            {"https://a.gov/year": "2027", "https://b.gov/day": "2026-12-31"},
            {"https://a.gov/year": "year", "https://b.gov/day": "day"},
            "https://a.gov/year",
        ),
    ],
)
def test_newest_coverage_compares_date_precision_bounds(tmp_path, dates, precisions, expected):
    docs = [
        ("https://a.gov/year", ("status",), 0.75),
        ("https://b.gov/day", ("status",), 0.75),
    ]
    assert _select(
        tmp_path,
        docs,
        keep_top=1,
        coverage=("status",),
        dates=dates,
        date_precisions=precisions,
        newest_coverage=["status"],
    ) == [expected]


def test_newest_coverage_honours_host_cap_and_uses_next_eligible_carrier(tmp_path):
    docs = [
        ("https://a.gov/announcement", ("announcement",), 0.75),
        ("https://a.gov/new-status", ("status",), 0.75),
        ("https://b.gov/older-status", ("status",), 0.75),
        ("https://c.gov/older-announcement", ("announcement",), 0.75),
    ]
    dates = {
        "https://a.gov/announcement": "2026-01-01",
        "https://a.gov/new-status": "2026-03-12",
        "https://b.gov/older-status": "2025-12-22",
        "https://c.gov/older-announcement": "2025-01-01",
    }
    assert _select(
        tmp_path,
        docs,
        keep_top=2,
        coverage=("announcement", "status"),
        dates=dates,
        newest_coverage=["announcement", "status"],
        max_per_host_per_target=1,
    ) == ["https://a.gov/announcement", "https://b.gov/older-status"]


@pytest.mark.parametrize(
    ("status_date", "status_grade", "expected"),
    [
        ("2025-01-01", 0.75, "https://c.gov/history"),
        ("2026-01-01", 0.75, "https://c.gov/history"),
        ("2026-02-01", 0.75, "https://b.gov/status"),
        ("2025-01-01", 1.0, "https://b.gov/status"),
    ],
)
def test_newest_coverage_rechecks_selected_carrier_after_host_cap(
    tmp_path, status_date, status_grade, expected
):
    docs = [
        ("https://a.gov/report", ("announcement", "status"), 0.75),
        ("https://a.gov/new-status", ("status",), 0.75),
        ("https://b.gov/status", ("status",), status_grade),
        ("https://c.gov/history", ("history",), 0.75),
    ]
    dates = {
        "https://a.gov/report": "2026-01-01",
        "https://a.gov/new-status": "2026-03-01",
        "https://b.gov/status": status_date,
        "https://c.gov/history": "2025-01-01",
    }
    assert set(
        _select(
            tmp_path,
            docs,
            keep_top=2,
            coverage=("announcement", "status", "history"),
            dates=dates,
            newest_coverage=["announcement", "status"],
            max_per_host_per_target=1,
        )
    ) == {"https://a.gov/report", expected}


def test_newest_coverage_reuses_a_carrier_that_wins_multiple_labels(tmp_path):
    docs = [
        ("https://a.gov/current", ("status", "delivery"), 0.75),
        ("https://b.gov/older-delivery", ("delivery",), 0.75),
        ("https://z.gov/empty", (), 1.0),
    ]
    dates = {
        "https://a.gov/current": "2026-03-12",
        "https://b.gov/older-delivery": "2025-12-22",
    }
    assert set(
        _select(
            tmp_path,
            docs,
            keep_top=2,
            coverage=("status", "delivery"),
            dates=dates,
            newest_coverage=["status", "delivery"],
        )
    ) == {"https://a.gov/current", "https://z.gov/empty"}


def test_newest_coverage_preserves_unlisted_coverage_and_url_tiebreak(tmp_path):
    docs = [
        ("https://z.gov/status", ("status",), 0.75),
        ("https://a.gov/status", ("status",), 0.75),
        ("https://b.gov/announcement", ("announcement",), 0.75),
        ("https://c.gov/construction", ("construction",), 0.75),
    ]
    dates = {
        "https://z.gov/status": "2026-03-12",
        "https://a.gov/status": "2026-03-12",
        "https://b.gov/announcement": "2025-01-01",
        "https://c.gov/construction": "2025-01-01",
    }
    assert _select(
        tmp_path,
        docs,
        keep_top=3,
        coverage=("status", "announcement", "construction"),
        dates=dates,
        newest_coverage=["status"],
    ) == [
        "https://a.gov/status",
        "https://b.gov/announcement",
        "https://c.gov/construction",
    ]


def test_newest_coverage_breaks_date_ties_by_uncovered_labels_before_url(tmp_path):
    docs = [
        ("https://a.gov/fees", ("fees",), 1.0),
        ("https://z.gov/permit", ("fees", "exemptions"), 1.0),
        ("https://b.gov/rules", ("process", "appeals"), 1.0),
    ]
    assert _select(
        tmp_path,
        docs,
        keep_top=2,
        coverage=("fees", "exemptions", "process", "appeals"),
        newest_coverage=["fees"],
        dates={url: "2026-01-01" for url, _, _ in docs},
    ) == ["https://z.gov/permit", "https://b.gov/rules"]


@pytest.mark.parametrize(
    ("older_labels", "older_grade", "expected"),
    [
        (("fees",), 0.75, {"new"}),
        (("fees", "rules"), 0.75, {"old", "new"}),
        (("fees",), 1.0, {"old"}),
    ],
)
def test_newest_coverage_survives_comparative_dedup(tmp_path, older_labels, older_grade, expected):
    records = [_record(tmp_path, name, "T") for name in ("old", "new")]
    Path(records[1]["path"]).write_text("new edition bytes", encoding="utf-8")
    records[0]["url"] = "https://a.gov/old"
    records[1]["url"] = "https://z.gov/new"
    reviewer = DocumentReviewer(
        document_description="records",
        keep_top=2,
        coverage={"fees": "fees", "rules": "rules"},
        newest_coverage=["fees"],
    )
    grades = {"old": _equal_grade(older_grade), "new": _equal_grade(0.75)}
    _stub_grades(reviewer, grades)
    for name, labels, date in (
        ("old", older_labels, "2024-01-01"),
        ("new", ("fees",), "2026-01-01"),
    ):
        grades[name]["evidence"] = _evidenced("dummy", coverage=labels, date=date)[
            "review_evidence"
        ]
    reviewer.review(records, [])
    assert {r["relative_path"] for r in records if r["review_selected"]} == expected


def _review_grounded_sources(tmp_path, sources, *, byte_families=None, **options):
    """Run both dedup passes and real grounding; replace only provider replies."""
    quotes = {label: f"The source supports {label}." for label in options["coverage"]}
    text = "\n".join(
        [
            "This document concerns Facility Delta.",
            "Facility Delta site.",
            "Direct project information.",
            *quotes.values(),
            *(source["quote"] for source in sources),
            *(source["date"] for source in sources if source.get("date")),
        ]
    )
    records, replies = {}, {}
    for source in sources:
        name = source["name"]
        record = _record(tmp_path, f"{name}.txt", "T")
        record["url"] = source["url"]
        marker = (byte_families or {}).get(name, name)
        Path(record["path"]).write_text(f"{marker}\n{text}", encoding="utf-8")
        records[name] = record
        evidence = {
            **_evidence(source["quote"]),
            "identity_quote": "This document concerns Facility Delta.",
            "scope": {"value": "Facility Delta", "quote": "Facility Delta site."},
            "claim_kind": {"value": "project fact", "quote": "Direct project information."},
            "source_date": (
                {"value": source["date"], "precision": "day", "quote": source["date"]}
                if source.get("date")
                else None
            ),
            "coverage": {label: {"quote": quotes[label]} for label in source["labels"]},
        }
        replies[source["url"]] = {
            "grade": source.get("grade", 3),
            "doc_kind": "project report",
            "reason": "Grounded source evidence",
            "evidence": evidence,
        }

    class Client(MeteredReviewClient):
        def respond(self, *, user_prompt, **kwargs):
            url = user_prompt.split("SOURCE_URL: ", 1)[1].split(" ", 1)[0]
            return {"data": replies[url], "cost": 0.0, "input_tokens": 0, "output_tokens": 0}

    reviewer = DocumentReviewer(document_description="Direct project information", **options)
    reviewer._client = Client()
    _, notes = reviewer.review(list(records.values()), [])
    assert reviewer.get_costs()["llm_calls"] == len(sources)
    assert not any(record.get("review_failed") for record in records.values())
    return records, notes


@pytest.mark.parametrize("identical_history", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_newest_coverage_keeps_host_eligible_complement_after_dedup(
    tmp_path, identical_history, reverse
):
    sources = [
        {
            "name": "current",
            "url": "https://a.gov/current",
            "labels": ["status"],
            "date": "2026-03-01",
            "quote": "The facility is currently under construction.",
        },
        {
            "name": "z-report",
            "url": "https://a.gov/report",
            "labels": ["status", "history"],
            "date": "2025-01-01",
            "quote": "Planning approval preceded construction.",
        },
        {
            "name": "b-history",
            "url": "https://b.gov/history",
            "labels": ["history"],
            "date": "2025-01-01",
            "quote": "Planning approval preceded construction.",
        },
    ]
    records, notes = _review_grounded_sources(
        tmp_path,
        sources[::-1] if reverse else sources,
        byte_families={"z-report": "history", "b-history": "history"}
        if identical_history
        else None,
        coverage={"status": "Current status", "history": "Historical milestones"},
        newest_coverage=["status"],
        keep_top=2,
        max_per_host_per_target=1,
    )
    assert {name for name, record in records.items() if record["review_selected"]} == {
        "current",
        "b-history",
    }
    assert not any("missing coverage" in note for note in notes)


@pytest.mark.parametrize("deduplicate", [False, True])
def test_newest_coverage_cross_host_copies_do_not_fill_extra_slots(tmp_path, deduplicate):
    sources = [
        {
            "name": name,
            "url": f"https://{name}.gov/status",
            "labels": ["status"],
            "date": "2026-03-01",
            "quote": quote,
        }
        for name, quote in (
            ("a", "The facility is currently under construction."),
            ("b", "The facility is currently under construction."),
            ("c", "The facility's first building has completed its foundation work."),
        )
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        coverage={"status": "Current status"},
        newest_coverage=["status"],
        keep_top=2,
        max_per_host_per_target=1,
        deduplicate_redundant=deduplicate,
    )
    assert {name for name, record in records.items() if record["review_selected"]} == (
        {"a", "c"} if deduplicate else {"a", "b"}
    )
    assert bool(records["b"].get("review_redundant")) is deduplicate


@pytest.mark.parametrize("max_per_host", [0, 1])
@pytest.mark.parametrize(
    ("older_grade", "older_date", "expected"),
    [(3, "2025-01-01", "a-new"), (4, "2025-01-01", "z-old"), (4, None, "a-new")],
)
def test_newest_coverage_preserves_byte_duplicate_freshness(
    tmp_path, older_grade, older_date, expected, max_per_host
):
    sources = [
        {
            "name": "a-new",
            "url": "https://a.gov/status",
            "labels": ["status"],
            "date": "2026-03-01",
            "quote": "The facility is currently under construction.",
        },
        {
            "name": "z-old",
            "url": "https://b.gov/status",
            "labels": ["status"],
            "date": older_date,
            "grade": older_grade,
            "quote": "The facility is currently under construction.",
        },
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        byte_families={"a-new": "same", "z-old": "same"},
        coverage={"status": "Current status"},
        newest_coverage=["status"],
        keep_top=1,
        max_per_host_per_target=max_per_host,
    )
    assert {name for name, record in records.items() if record["review_selected"]} == {expected}
    assert sum(bool(record.get("review_redundant")) for record in records.values()) == 1


@pytest.mark.parametrize("labels", [["status", "fees"], ["fees", "status"]])
def test_newest_coverage_byte_family_respects_label_order_without_duplicate_slots(tmp_path, labels):
    sources = [
        {
            "name": name,
            "url": f"https://{name}.gov/report",
            "labels": [label],
            "date": "2026-03-01",
            "quote": "The facility has published project information.",
        }
        for name, label in (("a-status", "status"), ("z-fees", "fees"))
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        byte_families={"a-status": "same", "z-fees": "same"},
        coverage={"status": "Current status", "fees": "Current fees"},
        newest_coverage=labels,
        keep_top=2,
    )
    selected = [record for record in records.values() if record["review_selected"]]
    assert len(selected) == 1
    assert list(selected[0]["review_evidence"]["coverage"]) == [labels[0]]
    assert sum(bool(record.get("review_redundant")) for record in records.values()) == 1


@pytest.mark.parametrize("newest", [False, True])
def test_byte_and_evidence_replacement_cycle_still_selects_a_primary(tmp_path, newest):
    sources = [
        {
            "name": "z-one",
            "url": "https://a.gov/report",
            "labels": ["status"],
            "date": None,
            "quote": "The facility has published current information.",
        },
        {
            "name": "c-one",
            "url": "https://b.gov/report",
            "labels": ["status"],
            "date": None,
            "quote": "The facility has published current information.",
        },
        {
            "name": "a-one",
            "url": "https://c.gov/report",
            "labels": ["status"],
            "date": None,
            "quote": "The facility has published current information.",
        },
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        byte_families={"z-one": "same", "a-one": "same"},
        coverage={"status": "Current status"},
        newest_coverage=["status"] if newest else None,
        keep_top=2,
    )
    assert any(record["review_selected"] for record in records.values())
    assert not any(
        record["review_selected"] and record.get("review_redundant") for record in records.values()
    )
    assert sum(records[name]["review_selected"] for name in ("z-one", "a-one")) <= 1


@pytest.mark.parametrize("newest", [False, True])
def test_byte_duplicate_default_keeper_keeps_grade_then_path_order(tmp_path, newest):
    sources = [
        {
            "name": name,
            "url": f"https://{host}.gov/report",
            "labels": ["status"],
            "date": None,
            "quote": "The facility has published project information.",
        }
        for name, host in (("a", "a"), ("z", "b"))
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        byte_families={"a": "same", "z": "same"},
        coverage={"status": "Current status"},
        newest_coverage=["status"] if newest else None,
        keep_top=2,
    )
    assert records["z"]["review_selected"]
    assert records["a"]["review_redundant"] and not records["a"]["review_selected"]


@pytest.mark.parametrize("max_per_host", [0, 1])
def test_consumed_byte_sibling_releases_distinct_evidence_fallback(tmp_path, max_per_host):
    sources = [
        {
            "name": "a-status",
            "url": "https://a.gov/status",
            "labels": ["status"],
            "date": "2026-03-01",
            "quote": "The facility has current operating information.",
        },
        {
            "name": "z-fees",
            "url": "https://b.gov/fees",
            "labels": ["fees"],
            "date": "2026-03-01",
            "quote": "The facility has published its current fees.",
        },
        {
            "name": "c-fallback",
            "url": "https://c.gov/fees",
            "labels": ["fees"],
            "date": "2025-01-01",
            "quote": "The facility has published its current fees.",
        },
    ]
    records, notes = _review_grounded_sources(
        tmp_path,
        sources,
        byte_families={"a-status": "same", "z-fees": "same"},
        coverage={"status": "Current status", "fees": "Current fees"},
        newest_coverage=["status", "fees"],
        keep_top=2,
        max_per_host_per_target=max_per_host,
    )
    assert {name for name, record in records.items() if record["review_selected"]} == {
        "a-status",
        "c-fallback",
    }
    assert not any("missing coverage" in note for note in notes)
    assert not records["c-fallback"].get("review_redundant")


@pytest.mark.parametrize("newest", [False, True])
def test_later_broader_selection_never_marks_an_earlier_selected_source_redundant(tmp_path, newest):
    sources = [
        {
            "name": "a-current",
            "url": "https://a.gov/report",
            "labels": ["status"],
            "date": "2026-03-01",
            "quote": "The facility has published current information.",
        },
        {
            "name": "b-broad",
            "url": "https://b.gov/report",
            "labels": ["status", "history"],
            "date": "2025-01-01",
            "quote": "The facility has published current information.",
        },
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        coverage={"status": "Current status", "history": "History"},
        newest_coverage=["status"] if newest else None,
        keep_top=2,
    )
    assert not any(
        record["review_selected"] and record.get("review_redundant") for record in records.values()
    )


@pytest.mark.parametrize("mode", ["default", "host", "edition"])
def test_byte_representative_cannot_hide_a_better_evidence_replacement(tmp_path, mode):
    edition = mode == "edition"
    quote = "Planning approval preceded construction."
    sources = [
        {
            "name": "a-narrow",
            "url": "https://a.gov/narrow",
            "labels": [] if edition else ["status"],
            "date": "2025-01-01" if edition else None,
            "quote": quote,
        },
        {
            "name": "b-broad",
            "url": "https://b.gov/broad",
            "labels": [] if edition else ["status", "history"],
            "date": "2026-01-01" if edition else None,
            "quote": quote,
        },
        {
            "name": "z-copy",
            "url": "https://a.gov/copy",
            "labels": [],
            "date": "2024-01-01" if edition else None,
            "quote": "Direct source information is available." if mode != "default" else quote,
        },
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        byte_families={"b-broad": "same", "z-copy": "same"},
        coverage={} if edition else {"status": "Current status", "history": "History"},
        prefer_newest=edition,
        keep_top=2,
        max_per_host_per_target=0 if mode == "default" else 1,
    )
    assert records["b-broad"]["review_selected"]
    assert not records["a-narrow"]["review_selected"]
    assert not any(
        record["review_selected"] and record.get("review_redundant") for record in records.values()
    )
    assert sum(records[name]["review_selected"] for name in ("b-broad", "z-copy")) == 1


def test_selection_hashes_each_primary_once_not_per_slot(tmp_path, monkeypatch):
    original = DocumentReviewer._record_content_hash
    seen = []

    def content_hash(record):
        seen.append(record["path"])
        return original(record)

    monkeypatch.setattr(DocumentReviewer, "_record_content_hash", staticmethod(content_hash))
    sources = [
        {
            "name": str(i),
            "url": f"https://host{i}.gov/status",
            "labels": ["status"],
            "date": "2026-03-01",
            "quote": f"Distinct source evidence number {i}.",
        }
        for i in range(4)
    ]
    records, _ = _review_grounded_sources(
        tmp_path,
        sources,
        coverage={"status": "Current status"},
        newest_coverage=["status"],
        keep_top=4,
    )
    assert all(record["review_selected"] for record in records.values())
    assert len(seen) == len(set(seen)) == len(sources)


def test_newest_coverage_does_not_change_review_prompt_or_cache_key():
    default = DocumentReviewer(
        document_description="records", coverage={"status": "current status"}
    )
    newest = DocumentReviewer(
        document_description="records",
        coverage={"status": "current status"},
        newest_coverage=["status"],
    )
    assert newest._review_prompt is default._review_prompt
    assert newest._cache_key("text") == default._cache_key("text")


def test_selection_without_coverage_keeps_grade_then_url_order(tmp_path):
    docs = [
        ("https://c.gov/doc", (), 1.0),
        ("https://a.gov/doc", (), 0.75),
        ("https://b.gov/doc", (), 0.75),
        ("https://d.gov/doc", (), 0.75),
    ]
    assert _select(tmp_path, docs, keep_top=3) == [
        "https://c.gov/doc",
        "https://a.gov/doc",
        "https://b.gov/doc",
    ]


def test_coverage_descriptions_render_per_target_without_shared_mutation(tmp_path):
    record = _record(tmp_path, "a.txt", "A")
    reviewer = DocumentReviewer(
        document_description="records", coverage={"role": "Records for {label}"}
    )
    _stub_grades(reviewer, {"a.txt": _equal_grade(1.0)})
    reviewer.review([record], [])
    import json

    assert json.loads(record["review_target_context"])["coverage"] == {"role": "Records for A"}
    assert reviewer._coverage == {"role": "Records for {label}"}


def test_missing_mandatory_content_is_a_valid_grade_one(tmp_path, monkeypatch):
    monkeypatch.setattr(
        document_utils, "extract_text_from_document", lambda _p: "identity only " * 30
    )
    evidence = _evidence("identity only")
    evidence["content_quote"] = None

    class Client(MeteredReviewClient):
        def respond(self, **_kwargs):
            return {
                "data": {
                    "grade": 1,
                    "doc_kind": "record",
                    "reason": "missing required content",
                    "evidence": evidence,
                }
            }

    record = _record(tmp_path, "a.txt", "A")
    reviewer = DocumentReviewer(document_description="mandatory requirements")
    reviewer._client = Client()
    reviewer.review([record], [])
    assert record["review_relevance"] == 0.25
    assert not record["review_selected"] and not record.get("review_failed")


def test_fabricated_top_grade_escalates_without_caching_success(tmp_path, monkeypatch):
    monkeypatch.setattr(
        document_utils, "extract_text_from_document", lambda _p: "source evidence " * 30
    )

    class Client(MeteredReviewClient):
        def __init__(self, quote):
            super().__init__()
            self.quote = quote
            self.calls = 0

        def respond(self, **_kwargs):
            self.calls += 1
            return {
                "data": {
                    "grade": 4,
                    "doc_kind": "record",
                    "reason": "source",
                    "evidence": _evidence(self.quote),
                }
            }

    small, large = Client("invented quote"), Client("source evidence")
    record = _record(tmp_path, "a.txt", "A")
    reviewer = DocumentReviewer(
        document_description="records", escalate_model="large", cache_dir=tmp_path / "cache"
    )
    reviewer._client, reviewer._escalation_client = small, large
    reviewer.review([record], [])
    assert record["review_selected"] and small.calls == large.calls == 1
    assert (
        "initial_error" in record["review_grade"].get("audit", {}) or record["review_initial_error"]
    )
    assert not list((tmp_path / "cache").glob("*-initial.json"))


@pytest.mark.parametrize("compatible", [True, False])
def test_source_date_is_only_a_same_scope_grade_tiebreaker(tmp_path, compatible):
    records = [_record(tmp_path, f"{name}.txt", "A") for name in ("a", "z")]
    reviewer = DocumentReviewer(
        document_description="records",
        keep_top=1,
        deduplicate_redundant=False,
        coverage={"role": "need"},
    )
    grades = {f"{name}.txt": _equal_grade(1.0) for name in ("a", "z")}
    _stub_grades(reviewer, grades)
    for name, year in (("a", "2020"), ("z", "2024")):
        evidence = grades[f"{name}.txt"]["evidence"]
        evidence["coverage"] = {"role": {"quote": "dummy"}}
        evidence["source_date"] = {"value": year, "precision": "year", "quote": "dummy"}
    if not compatible:
        grades["z.txt"]["evidence"]["scope"]["value"] = "different phase"
    reviewer.review(records, [])
    assert [r["review_selected"] for r in records] == (
        [False, True] if compatible else [True, False]
    )


def test_forged_cached_quote_is_not_a_successful_reuse(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(
        document_utils, "extract_text_from_document", lambda _p: "source evidence " * 30
    )
    record = _record(tmp_path, "a.txt", "A")
    cache = tmp_path / "cache"
    reviewer = DocumentReviewer(document_description="records", cache_dir=cache)
    reviewer._client = _LevelClient(4)
    reviewer.review([record], [])
    (entry,) = cache.glob("*.json")
    payload = json.loads(entry.read_text())
    payload["llm"]["evidence"]["content_quote"] = "fabricated"
    entry.write_text(json.dumps(payload), encoding="utf-8")
    reviewer.review([record], [])
    assert record["review_selected"] and not record["review_cached"]
    assert len(reviewer._client.prompts) == 2
    assert not reviewer._grade_memo


def _shared_records(tmp_path, names):
    """Source-only records: no roster, no target metadata, one shared group."""
    records = [_record(tmp_path, name, "unused") for name in names]
    for record in records:
        record.pop("target_metadata")
        record.pop("target_label")
    return records


def _primary(relevance=0.9):
    return {"is_primary": True, "relevance": relevance, "doc_kind": "permit", "reason": "fixture"}


def _guidance():
    return {"is_primary": False, "relevance": 0.1, "doc_kind": "guidance", "reason": "fixture"}


def test_source_only_group_qualifies_independent_permits_and_rejects_guidance(tmp_path):
    permits = [f"permit-{n}.pdf" for n in range(1, 4)]
    guidance = ["guidelines.pdf", "policy.pdf"]
    records = _shared_records(tmp_path, [*guidance[:1], *permits, *guidance[1:]])
    reviewer = DocumentReviewer(
        document_description="issued permits", keep_top=5, deduplicate_redundant=False
    )
    _stub_grades(
        reviewer, {**{n: _primary() for n in permits}, **{n: _guidance() for n in guidance}}
    )
    reviewer.review(records, [])
    selected = {Path(r["path"]).name for r in records if r["review_selected"]}
    assert selected == set(permits)
    assert not any(r.get("review_redundant") for r in records)


def test_source_only_group_cap_is_one_shared_keep_top(tmp_path):
    """keep_top bounds the whole shared group, not each facility."""
    names = [f"permit-{n}.pdf" for n in range(1, 7)]
    records = _shared_records(tmp_path, names)
    reviewer = DocumentReviewer(
        document_description="issued permits", keep_top=5, deduplicate_redundant=False
    )
    _stub_grades(reviewer, {n: _primary(0.9 - i / 100) for i, n in enumerate(names)})
    reviewer.review(records, [])
    selected = [Path(r["path"]).name for r in records if r["review_selected"]]
    assert len(selected) == 5 and "permit-6.pdf" not in selected


def test_source_only_default_keep_top_keeps_a_single_permit(tmp_path):
    """The default cap is why a shared collection must configure keep_top deliberately."""
    names = ["permit-1.pdf", "permit-2.pdf"]
    records = _shared_records(tmp_path, names)
    reviewer = DocumentReviewer(document_description="issued permits", deduplicate_redundant=False)
    _stub_grades(reviewer, {n: _primary() for n in names})
    reviewer.review(records, [])
    assert sum(r["review_selected"] for r in records) == 1


def test_shared_record_under_a_target_template_is_held_and_the_batch_still_grades(tmp_path):
    [shared] = _shared_records(tmp_path, ["shared.pdf"])
    bound = _record(tmp_path, "bound.pdf", "A")
    reviewer = DocumentReviewer(
        document_description="Records for {label}", deduplicate_redundant=False
    )
    _stub_grades(reviewer, {n: _primary() for n in ("shared.pdf", "bound.pdf")})
    graded, grade = [], reviewer._grade
    reviewer._grade = lambda text, **kw: graded.append(text.split(" ", 1)[0]) or grade(text, **kw)
    reviewer.review([shared, bound], [])
    assert graded == ["bound.pdf"]
    assert bound["review_selected"] and not bound.get("review_failed")
    assert shared["review_failed"] and shared["review_retryable"] is False
    assert shared["review_error"] == (
        "shared-scope document cannot be graded: "
        "document_description or coverage requires target fields"
    )
    assert not record_is_curated(shared, review_ran=True)


def test_target_record_missing_a_template_field_fails_before_client_setup(tmp_path):
    record = _record(tmp_path, "a.pdf", "A")
    record["target_metadata"] = {"other": "A"}
    reviewer = DocumentReviewer(document_description="Records for {label}")
    reviewer._ensure_client = pytest.fail  # type: ignore[method-assign]
    with pytest.raises(ValueError, match=r"targets\[0\]: Missing required template token: label"):
        reviewer.review([record], [])
    assert not any(field.startswith("review_") for field in record)


# --- Step 12b R1: diagnosable grounding failures -------------------------------------------


def _grounding_failure(segments, **evidence_overrides):
    reviewer = DocumentReviewer(document_description="records", coverage={"role": "need"})
    evidence = _evidence("anchor")
    evidence.update(evidence_overrides)
    with pytest.raises(document_reviewer.ReviewError) as caught:
        reviewer._verify_evidence({**_equal_grade(1.0), "evidence": evidence}, segments)
    return caught.value


def test_ungrounded_quote_names_kind_and_path_but_keeps_text_out_of_the_message():
    error = _grounding_failure(["anchor text"], content_quote="fabricated words")
    assert str(error) == "invalid document grade evidence: ungrounded evidence.content_quote"
    assert error.failure == {
        "kind": "ungrounded",
        "paths": ["evidence.content_quote"],
        "quotes": {"evidence.content_quote": "fabricated words"},
    }


def test_every_failing_path_is_named_including_structured_and_coverage_quotes():
    error = _grounding_failure(
        ["anchor text"],
        scope={"value": "s", "quote": "invented scope"},
        coverage={"role": {"quote": "invented coverage", "scope": "s"}},
    )
    assert error.failure["paths"] == ["evidence.scope", "evidence.coverage.role"]
    assert str(error).endswith("ungrounded evidence.scope, evidence.coverage.role")


@pytest.mark.parametrize(
    ("segments", "quote"),
    [
        (["anchor alpha The Regu", "la tion beta"], "The Regula"),  # straddles a sample boundary
        (["anchor alpha The Regu", "la tion beta"], "The Regulation"),  # word completed past a cut
    ],
)
def test_quote_across_a_sample_boundary_is_ungrounded(segments, quote):
    error = _grounding_failure(segments, content_quote=quote)
    assert error.failure["kind"] == "ungrounded"
    assert error.failure["paths"] == ["evidence.content_quote"]


def test_contract_mismatch_is_distinct_from_an_ungrounded_quote():
    reviewer = DocumentReviewer(document_description="records")
    grade = {**_equal_grade(0.25), "evidence": _evidence("anchor")}  # is_primary contradicts level
    with pytest.raises(document_reviewer.ReviewError) as caught:
        reviewer._verify_evidence(grade, ["anchor text"])
    assert str(caught.value) == "invalid document grade evidence: contract"
    assert caught.value.failure == {"kind": "contract", "paths": [], "quotes": {}}


def test_rejected_quote_text_is_truncated_to_300_characters():
    error = _grounding_failure(["anchor text"], content_quote="x" * 400)
    assert error.failure["quotes"]["evidence.content_quote"] == "x" * 300


def _grounding_client(quote: str):
    class Client(MeteredReviewClient):
        def respond(self, **_kwargs):
            evidence = _evidence("source evidence")
            evidence["content_quote"] = quote
            return {"data": {"grade": 4, "doc_kind": "source", "reason": "r", "evidence": evidence}}

    return Client()


def test_review_audit_keeps_failure_detail_and_notes_count_grounding_failures(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        document_utils, "extract_text_from_document", lambda _p: "source evidence " * 100
    )
    record = _record(tmp_path, "source.txt", "A")
    reviewer = DocumentReviewer(document_description="records", cache_dir=tmp_path / "cache")
    reviewer._client = _grounding_client("document dated")
    notes: list[str] = []
    reviewer.review([record], notes)
    assert record["review_failed"] and record["review_retryable"] is False
    assert record["review_initial_error"] == (
        "invalid document grade evidence: ungrounded evidence.content_quote"
    )
    assert record["review_error"] == "review unverifiable: " + record["review_initial_error"]
    assert record["review_initial_failure"] == {
        "kind": "ungrounded",
        "paths": ["evidence.content_quote"],
        "quotes": {"evidence.content_quote": "document dated"},
    }
    assert any("0 repaired, 1 unverifiable" in note for note in notes)
    assert not _cached_grades(tmp_path / "cache")


def test_a_grounding_failure_costs_one_call_plus_one_repair_and_a_malformed_one_two(
    tmp_path, monkeypatch
):
    """Pin the metering contract: a grounding failure gets one repair; malformed replies a retry."""
    monkeypatch.setattr(
        document_utils, "extract_text_from_document", lambda _p: "source evidence " * 100
    )
    record = _record(tmp_path, "source.txt", "A")
    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = _grounding_client("invented")
    reviewer.review([record], [])
    assert reviewer.get_costs()["llm_calls"] == 2 and record["review_failed"]

    malformed = _record(tmp_path, "malformed.txt", "B")
    replies = iter([{"data": {"grade": 9}}, None])

    class Flaky(MeteredReviewClient):
        def respond(self, **_kwargs):
            return next(replies) or {
                "data": {
                    "grade": 4,
                    "doc_kind": "k",
                    "reason": "r",
                    "evidence": _evidence("source evidence"),
                }
            }

    other = DocumentReviewer(document_description="records")
    other._client = Flaky()
    other.review([malformed], [])
    assert malformed["review_selected"] and other.get_costs()["llm_calls"] == 2


class _ContractClient(MeteredReviewClient):
    """Answers with the queued evidence objects, recording each follow-up."""

    def __init__(self, *evidence: dict) -> None:
        super().__init__()
        self.evidence = list(evidence)
        self.follow_ups: list = []

    def respond(self, *, follow_up=None, **_kwargs):
        self.follow_ups.append(follow_up)
        evidence = self.evidence.pop(0)
        return {"data": {"grade": 4, "doc_kind": "k", "reason": "r", "evidence": evidence}}


def _contract_review(tmp_path, monkeypatch, client):
    monkeypatch.setattr(
        document_utils, "extract_text_from_document", lambda _p: "source evidence " * 100
    )
    record = _record(tmp_path, "source.txt", "A")
    reviewer = DocumentReviewer(document_description="records")
    reviewer._client = client
    reviewer.review([record], [])
    return reviewer, record


def _object_quote_evidence() -> dict:
    """The observed slip: a quote field answered in the ``{value, quote}`` shape of ``scope``."""
    return {**_evidence("source evidence"), "identity_quote": {"value": "v", "quote": "source"}}


def test_a_contract_breaking_reply_is_retried_with_its_named_violations(tmp_path, monkeypatch):
    client = _ContractClient(_object_quote_evidence(), _evidence("source evidence"))
    reviewer, record = _contract_review(tmp_path, monkeypatch, client)
    assert record["review_selected"] and reviewer.get_costs()["llm_calls"] == 2
    assert client.follow_ups[0] is None
    assistant, user = client.follow_ups[1]
    assert json.loads(assistant["content"])["evidence"] == _object_quote_evidence()
    assert "- evidence.identity_quote: must be string or null\n" in user["content"]


def test_a_repeated_contract_break_fails_naming_the_violation(tmp_path, monkeypatch):
    client = _ContractClient(_object_quote_evidence(), _object_quote_evidence())
    reviewer, record = _contract_review(tmp_path, monkeypatch, client)
    assert record["review_failed"] and reviewer.get_costs()["llm_calls"] == 2
    assert record["review_error"] == (
        "invalid LLM grade: evidence.identity_quote: must be string or null"
    )


# --- Step 12b R2: one bounded grounding repair ------------------------------------------------

_RUN_TOGETHER = "The permit documentdated May 2008 authorizes operation. "


class _RepairClient(MeteredReviewClient):
    """First answer is paraphrased (``document dated``); a repair may answer verbatim."""

    def __init__(self, *quotes: str) -> None:
        super().__init__()
        self.quotes = list(quotes)
        self.follow_ups: list = []

    def respond(self, *, text, schema, system_prompt, user_prompt, follow_up=None):
        self.follow_ups.append(follow_up)
        quote = self.quotes.pop(0)
        evidence = _evidence("documentdated")
        evidence["content_quote"] = quote
        return {"data": {"grade": 4, "doc_kind": "permit", "reason": "r", "evidence": evidence}}


def _repair_review(tmp_path, monkeypatch, client, **kwargs):
    monkeypatch.setattr(document_utils, "extract_text_from_document", lambda _p: _RUN_TOGETHER * 30)
    record = _record(tmp_path, "permit.txt", "A")
    reviewer = DocumentReviewer(
        document_description="permits", cache_dir=tmp_path / "cache", **kwargs
    )
    reviewer._client = client
    notes: list[str] = []
    reviewer.review([record], notes)
    return reviewer, record, notes


def test_one_repair_turns_a_paraphrased_quote_into_a_verbatim_grade(tmp_path, monkeypatch):
    client = _RepairClient("document dated", "documentdated")
    reviewer, record, notes = _repair_review(tmp_path, monkeypatch, client)
    assert record["review_selected"] and not record.get("review_failed")
    assert len(client.follow_ups) == 2 and client.follow_ups[0] is None
    assert reviewer.get_costs()["llm_calls"] == 2
    assert record["review_initial_repair"]["kind"] == "ungrounded"
    assert record["review_initial_repair"]["quotes"] == {"evidence.content_quote": "document dated"}
    assert any("1 repaired" in note for note in notes)


def test_review_cost_totals_preserve_sub_microdollar_charges(tmp_path, monkeypatch):
    class SmallChargeClient(_RepairClient):
        def respond(self, **kwargs):
            return {
                **super().respond(**kwargs),
                "cost": 0.00000012,
                "input_tokens": 10,
                "output_tokens": 2,
            }

    reviewer, _, _ = _repair_review(tmp_path, monkeypatch, SmallChargeClient("documentdated"))
    assert reviewer.get_costs()["total_cost_usd"] == 0.00000012


def test_repair_names_the_rejected_text_but_never_supplies_source_text(tmp_path, monkeypatch):
    client = _RepairClient("document dated", "documentdated")
    _repair_review(tmp_path, monkeypatch, client)
    assistant, user = client.follow_ups[1]
    assert assistant["role"] == "assistant" and "document dated" in assistant["content"]
    assert user["role"] == "user"
    for expected in ("evidence.content_quote", "document dated", "character for character"):
        assert expected in user["content"]
    assert "documentdated" not in user["content"]
    assert "[...]" in user["content"]


def test_repaired_grade_is_cached_under_the_unchanged_key_and_reused_free(tmp_path, monkeypatch):
    _repair_review(tmp_path, monkeypatch, _RepairClient("document dated", "documentdated"))
    repaired = {p.name for p in (tmp_path / "cache").glob("*.json")}
    clean_root = tmp_path / "clean"
    clean_root.mkdir()
    _repair_review(clean_root, monkeypatch, _RepairClient("documentdated"))
    assert repaired == {p.name for p in (clean_root / "cache").glob("*.json")}
    assert len(repaired) == 1
    again = _RepairClient()  # a second run must not call the model
    _, record, _ = _repair_review(tmp_path, monkeypatch, again)
    assert record["review_cached"] and record["review_selected"] and not again.follow_ups


def test_a_second_ungrounded_answer_fails_closed_after_exactly_two_calls(tmp_path, monkeypatch):
    client = _RepairClient("document dated", "documents dated")
    reviewer, record, notes = _repair_review(tmp_path, monkeypatch, client)
    assert record["review_failed"] and not record["review_selected"]
    assert record["review_error"].endswith("ungrounded evidence.content_quote")
    assert reviewer.get_costs()["llm_calls"] == 2
    assert not _cached_grades(tmp_path / "cache")
    assert any("0 repaired, 1 unverifiable" in note for note in notes)


def test_a_malformed_repair_answer_keeps_the_original_grounding_failure(tmp_path, monkeypatch):
    class Client(_RepairClient):
        def respond(self, **kwargs):
            if kwargs.get("follow_up"):
                self.follow_ups.append(kwargs["follow_up"])
                return {"data": {"grade": 9}}
            return super().respond(**kwargs)

    client = Client("document dated")
    _, record, _ = _repair_review(tmp_path, monkeypatch, client)
    assert record["review_failed"]
    assert record["review_error"].endswith("ungrounded evidence.content_quote")


def test_repair_draws_on_the_attempt_budget(tmp_path, monkeypatch):
    from psweep.discovery.attempt_budget import AttemptBudget

    client = _RepairClient("document dated", "documentdated")
    reviewer, record, _ = _repair_review(
        tmp_path, monkeypatch, client, attempt_budget=AttemptBudget(max_review_calls=1)
    )
    assert record["review_failed"] and record["review_budget_exhausted"]
    assert reviewer.get_costs()["llm_calls"] == 1


def test_provider_errors_are_not_repaired(tmp_path, monkeypatch):
    class Client(_RepairClient):
        def respond(self, **kwargs):
            self.follow_ups.append(kwargs.get("follow_up"))
            raise RuntimeError("provider down")

    client = Client()
    _, record, _ = _repair_review(tmp_path, monkeypatch, client)
    assert record["review_failed"] and "LLM grade call failed" in record["review_error"]
    assert len(client.follow_ups) == 1


def test_a_valid_first_answer_is_never_repaired(tmp_path, monkeypatch):
    client = _RepairClient("documentdated")
    reviewer, record, _ = _repair_review(tmp_path, monkeypatch, client)
    assert record["review_selected"] and "review_initial_repair" not in record
    assert reviewer.get_costs()["llm_calls"] == 1


# --- Step 12b R3: convergent terminal outcome ---------------------------------------------


def _cached_run(tmp_path, monkeypatch, client, *, description="permits", **kwargs):
    """Review one unchanged document against a shared cache directory."""
    monkeypatch.setattr(document_utils, "extract_text_from_document", lambda _p: _RUN_TOGETHER * 30)
    record = _record(tmp_path, "permit.txt", "A")
    reviewer = DocumentReviewer(
        document_description=description, cache_dir=tmp_path / "cache", **kwargs
    )
    reviewer._client = client
    notes: list[str] = []
    reviewer.review([record], notes)
    return reviewer, record, notes


def test_a_failed_repair_is_a_terminal_visible_unverifiable_outcome(tmp_path, monkeypatch):
    from psweep.utils.retry import is_retryable

    client = _RepairClient("document dated", "documents dated")
    reviewer, record, notes = _cached_run(tmp_path, monkeypatch, client)
    assert record["review_failed"] and record["review_unverifiable"]
    assert record["review_retryable"] is False and not is_retryable(record)
    assert not record["review_selected"]
    assert record["review_error"].startswith("review unverifiable: invalid document grade evidence")
    assert "unverifiable" in record["review_reason"]  # visible in review.csv `llm_reason`
    assert record["review_initial_failure"]["kind"] == "ungrounded"
    assert any("0 repaired, 1 unverifiable" in note for note in notes)
    (entry,) = (tmp_path / "cache").glob("*.json")
    assert entry.stem == reviewer._cache_key(
        reviewer._document_text(str(tmp_path / "permit.txt")), "", record["review_target_context"]
    )
    assert "llm" not in json.loads(entry.read_text())


def test_the_same_inputs_are_never_billed_again_and_the_partition_can_complete(
    tmp_path, monkeypatch
):
    from psweep.utils.retry import is_retryable

    _cached_run(tmp_path, monkeypatch, _RepairClient("document dated", "documents dated"))
    again = _RepairClient()
    reviewer, record, _ = _cached_run(tmp_path, monkeypatch, again)
    assert not again.follow_ups and reviewer.get_costs()["llm_calls"] == 0
    assert record["review_unverifiable"] and not is_retryable(record)
    assert record["review_initial_failure"]["quotes"] == {
        "evidence.content_quote": "documents dated"
    }


def test_a_changed_grading_input_retries_automatically(tmp_path, monkeypatch):
    _cached_run(tmp_path, monkeypatch, _RepairClient("document dated", "documents dated"))
    retry = _RepairClient("documentdated")
    _, record, _ = _cached_run(tmp_path, monkeypatch, retry, description="issued air permits")
    assert record["review_selected"] and not record.get("review_unverifiable")
    assert len(retry.follow_ups) == 1


def test_an_unverifiable_entry_from_another_quote_matcher_is_retried(tmp_path, monkeypatch):
    from psweep.discovery import document_reviewer

    _cached_run(tmp_path, monkeypatch, _RepairClient("document dated", "documents dated"))
    monkeypatch.setattr(document_reviewer, "MATCHER_VERSION", "next")
    retry = _RepairClient("documentdated")
    _, record, _ = _cached_run(tmp_path, monkeypatch, retry)
    assert record["review_selected"] and not record.get("review_unverifiable")
    assert retry.follow_ups == [None]


def test_provider_failure_and_budget_exhaustion_stay_retryable_with_no_negative_entry(
    tmp_path, monkeypatch
):
    from psweep.discovery.attempt_budget import AttemptBudget

    class Down(_RepairClient):
        def respond(self, **_kwargs):
            raise RuntimeError("provider down")

    _, record, _ = _cached_run(tmp_path, monkeypatch, Down())
    assert record["review_retryable"] is True and "review_unverifiable" not in record
    other = tmp_path / "budget"
    other.mkdir()
    _, record, _ = _cached_run(
        other,
        monkeypatch,
        _RepairClient("document dated", "documentdated"),
        attempt_budget=AttemptBudget(max_review_calls=1),
    )
    assert record["review_retryable"] is True and "review_unverifiable" not in record
    assert not list((tmp_path / "cache").glob("*.json"))
    assert not list((other / "cache").glob("*.json"))


def test_an_unverifiable_document_with_an_escalation_route_is_also_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(document_utils, "extract_text_from_document", lambda _p: _RUN_TOGETHER * 30)

    def review(small, large):
        record = _record(tmp_path, "permit.txt", "A")
        reviewer = DocumentReviewer(
            document_description="permits", escalate_model="large", cache_dir=tmp_path / "cache"
        )
        reviewer._client, reviewer._escalation_client = small, large
        reviewer.review([record], [])
        return record

    small, large = _RepairClient("document dated"), _RepairClient("documents dated")
    record = review(small, large)
    assert record["review_unverifiable"] and record["review_retryable"] is False
    assert small.follow_ups == [None] and large.follow_ups == [None]  # no repair with escalation
    again = _RepairClient()
    second = review(again, again)
    assert second["review_unverifiable"] and not again.follow_ups


@pytest.mark.parametrize(("decision", "curated"), [("keep", True), ("reject", False)])
def test_human_decision_resolves_an_unverifiable_document(tmp_path, monkeypatch, decision, curated):
    _, record, _ = _cached_run(
        tmp_path, monkeypatch, _RepairClient("document dated", "documents dated")
    )
    assert not record_is_curated(record, review_ran=True)
    record["human_decision"] = decision
    assert record_is_curated(record, review_ran=True) is curated
