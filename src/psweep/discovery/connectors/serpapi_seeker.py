"""SerpApi-based seeker connector for web search discovery."""

from __future__ import annotations

import os
import re
import threading
import time
from itertools import zip_longest
from typing import Any
from urllib.parse import urlencode, urlsplit

from psweep.discovery.constants import RESERVED_SEARCH_PARAMS
from psweep.discovery.targets import render_target_template
from psweep.discovery.urls import canonical_url, url_host
from psweep.utils.file_io import atomic_json
from psweep.utils.retry import compute_backoff, http_status, is_transient_error
from psweep.exceptions import AttemptBudgetExceeded
from .base import BaseSeekerConnector, SeekerInput
from psweep.discovery.network import send_get
from psweep.security import resolve_tls_verification


class SerpApiSearchBudgetExceeded(AttemptBudgetExceeded):
    """Live attempts were denied; completed and cached queries are still usable."""

    def __init__(self, message: str, candidates: list[dict[str, Any]]) -> None:
        self.candidates = candidates
        super().__init__(message)


class SerpApiSearchTimeout(RuntimeError):  # noqa: N818 - public exception name
    """Explicit incomplete search, carrying results from completed queries."""

    def __init__(self, candidates: list[dict[str, Any]], query_errors: list[str]) -> None:
        self.candidates = candidates
        self.query_errors = query_errors
        super().__init__("; ".join(query_errors))


def _is_search_timeout(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    try:
        from requests.exceptions import Timeout
    except ImportError:
        return False
    return isinstance(exc, Timeout)


class SerpApiSeeker(BaseSeekerConnector):
    """SerpApi web search; ``search.params.engine`` picks the engine."""

    def __init__(
        self,
        api_key: str | None = None,
        ssl_verify: bool | None = None,
        retry_max_attempts: int = 3,
        retry_initial_backoff_seconds: float = 1.0,
        retry_max_backoff_seconds: float = 8.0,
        min_request_interval_seconds: float = 0.0,
        cache_dir: str | None = None,
        cache_ttl_seconds: float = 0.0,
        cache_refresh: bool = False,
        timeout_seconds: float = 45,
        before_request=None,
    ):
        """
        Initialize SerpApi seeker connector.

        Parameters
        ----------
        api_key : str | None
            Optional override for SERPAPI_API_KEY env var.
            If not provided, read from SERPAPI_API_KEY.
        ssl_verify : bool | None
            Optional override for TLS verification behavior.
            If omitted, defaults to env-driven value from
            SERPAPI_SSL_VERIFY / PSWEEP_SSL_VERIFY (verified by default).
        """
        self.api_key = api_key or os.getenv("SERPAPI_API_KEY")
        self.ssl_verify = self._resolve_ssl_verify(ssl_verify)
        self.retry_max_attempts = max(1, int(retry_max_attempts))
        self.retry_initial_backoff_seconds = max(0.0, float(retry_initial_backoff_seconds))
        self.retry_max_backoff_seconds = max(0.0, float(retry_max_backoff_seconds))
        self.min_request_interval_seconds = max(0.0, float(min_request_interval_seconds))
        self._last_request_monotonic = 0.0
        self._rate_limit_lock = threading.Lock()
        # Live outbound attempts, including retries and failed/time-out requests.
        # Cache hits are free; actual provider billing for failures is unknown.
        self._attempt_count_lock = threading.Lock()
        self.queries_run: int = 0
        self.query_results: list[dict[str, Any]] = []
        # Optional on-disk result cache so re-running acquire during tuning does
        # not re-pay SerpApi for identical queries. Keyed on the request params.
        self.cache_dir = cache_dir
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        # When True, ignore existing cache entries on read (forcing a fresh
        # live fetch) while still writing new results. Drives the discover
        # ``--fresh`` "start fresh" semantics without discarding the cache
        # for subsequent tuning runs.
        self.cache_refresh = bool(cache_refresh)
        self.timeout_seconds = timeout_seconds
        self.before_request = before_request
        self._ensure_prepared()

    def _respect_rate_limit(self) -> None:
        if self.min_request_interval_seconds <= 0:
            return

        with self._rate_limit_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_monotonic
            remaining = self.min_request_interval_seconds - elapsed
            if remaining > 0:
                time.sleep(remaining)
                now = time.monotonic()
            self._last_request_monotonic = now

    @staticmethod
    def _is_transient_search_error(exc: Exception) -> bool:
        return _is_search_timeout(exc) or is_transient_error(exc)

    def _backoff_for_attempt(self, attempt: int) -> float:
        return compute_backoff(
            attempt,
            initial_backoff_seconds=self.retry_initial_backoff_seconds,
            max_backoff_seconds=self.retry_max_backoff_seconds,
        )

    def _execute_search_with_retry(self, search_callable, params: dict[str, Any]) -> dict[str, Any]:
        last_exc: BaseException | None = None

        for attempt in range(1, self.retry_max_attempts + 1):
            if self.before_request is not None:
                self.before_request()
            try:
                self._respect_rate_limit()
                with self._attempt_count_lock:
                    self.queries_run += 1
                return search_callable(params)
            except Exception as exc:
                last_exc = exc
                if attempt >= self.retry_max_attempts or not self._is_transient_search_error(exc):
                    raise
                delay = self._backoff_for_attempt(attempt + 1)
                if delay > 0:
                    time.sleep(delay)

        if last_exc is not None:
            raise last_exc
        return {}

    @staticmethod
    def _resolve_ssl_verify(explicit: bool | None) -> bool:
        """Resolve the public-only TLS compatibility option explicitly."""
        return resolve_tls_verification("SERPAPI_SSL_VERIFY", explicit)

    def _ensure_prepared(self) -> None:
        """Verify SerpApi credentials are explicitly configured."""
        if not self.api_key:
            raise ValueError(
                "SerpApi connector requires the SERPAPI_API_KEY "
                "environment variable or api_key parameter."
            )

    def discover(self, seeker_input: SeekerInput) -> list[dict[str, Any]]:
        """Run each rendered query; return candidates deduped by URL.

        Results are interleaved by rank across queries (every query's
        first hit, then every second hit, ...), so a per-target selection
        cap keeps each query's best results instead of the first query's.

        Raises ``ValueError`` when no query renders,
        ``SerpApiSearchTimeout`` (carrying completed results) when a query
        times out after retries, and ``RuntimeError`` otherwise.
        """
        rendered_queries = resolve_search_queries(seeker_input)
        if not rendered_queries:
            raise ValueError("No search query could be rendered from the configured templates.")

        search_callable = self._build_search_callable()

        ranked_by_query: list[list[dict[str, Any]]] = []
        timeout_errors: list[str] = []
        budget_error: AttemptBudgetExceeded | None = None
        for rendered_query in rendered_queries:
            try:
                params = self._build_search_params(seeker_input, rendered_query)
                results = self._cache_get(params)
                cache_hit = results is not None
                if results is None:
                    if budget_error is not None:
                        ranked_by_query.append([])
                        continue
                    results = self._execute_search_with_retry(search_callable, params)
                self._validate_response(results)
                if not cache_hit:
                    self._cache_put(params, results)
            except AttemptBudgetExceeded as exc:
                budget_error = exc
                ranked_by_query.append([])
                continue
            except Exception as exc:
                if http_status(exc) == 401:
                    query = self._sanitize_error_message(rendered_query)
                    raise RuntimeError(
                        f"SerpApi search failed for query '{query}': HTTP 401 Unauthorized. "
                        "Check the configured API key. An exported value takes precedence "
                        "over .env for SERPAPI_API_KEY in the CLI."
                    ) from None
                sanitized_message = self._sanitize_error_message(str(exc))
                if _is_search_timeout(exc):
                    timeout_errors.append(
                        f"SerpApi search failed for query '{rendered_query}': {sanitized_message}"
                    )
                    continue
                raise RuntimeError(
                    f"SerpApi search failed for query '{rendered_query}': {sanitized_message}"
                ) from exc

            engine = str(params["engine"])
            normalized = self._normalize_results(results, rendered_query, engine)
            per_query: dict[str, dict[str, Any]] = {}
            for candidate in normalized:
                per_query.setdefault(candidate["url"], candidate)
            limited = list(per_query.values())[: seeker_input.max_results]
            self.query_results.append(
                {
                    "query": rendered_query,
                    "cache_hit": cache_hit,
                    "returned": len(normalized),
                    "unique": len(per_query),
                    "retained": len(limited),
                    "limit": seeker_input.max_results,
                    "engine_redirects": self._engine_redirects(results, engine),
                }
            )
            ranked_by_query.append(limited)

        deduped_candidates = _interleave_by_rank(ranked_by_query)
        if budget_error is not None:
            raise SerpApiSearchBudgetExceeded(
                str(budget_error), deduped_candidates
            ) from budget_error
        if timeout_errors:
            raise SerpApiSearchTimeout(deduped_candidates, timeout_errors)
        return deduped_candidates

    @staticmethod
    def _validate_response(response: Any) -> None:
        """Accept confirmed empty searches; reject errors and malformed results."""
        if not isinstance(response, dict):
            msg = "SerpApi response must be an object"
            raise TypeError(msg)
        if response.get("error"):
            metadata = response.get("search_metadata")
            information = response.get("search_information")
            confirmed_empty = (
                response["error"] == "Google hasn't returned any results for this query."
                and isinstance(metadata, dict)
                and metadata.get("status") == "Success"
                and isinstance(information, dict)
                and information.get("organic_results_state") == "Fully empty"
                and not response.get("organic_results")
                and not response.get("news_results")
            )
            if not confirmed_empty:
                raise RuntimeError(str(response["error"]))
        for field in ("organic_results", "news_results"):
            if field in response and (
                not isinstance(response[field], list)
                or not all(isinstance(row, dict) for row in response[field])
            ):
                msg = f"SerpApi response.{field} must be an array of objects"
                raise ValueError(msg)

    # -- result cache ------------------------------------------------------

    def _cache_path(self, params: dict[str, Any]):
        """Return the cache file path for a query's params, or None if disabled.

        Keyed on the request params with the API key removed so the same query
        maps to the same file across runs (and never persists a credential).
        """
        if not self.cache_dir:
            return None
        import hashlib
        import json
        from pathlib import Path

        safe = {k: v for k, v in params.items() if k != "api_key"}
        blob = json.dumps(safe, sort_keys=True, default=str)
        digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]
        return Path(self.cache_dir) / f"{digest}.json"

    def _cache_get(self, params: dict[str, Any]) -> dict[str, Any] | None:
        if self.cache_refresh:
            return None
        path = self._cache_path(params)
        if path is None or not path.exists():
            return None
        if self.cache_ttl_seconds > 0:
            import time

            if time.time() - path.stat().st_mtime > self.cache_ttl_seconds:
                return None
        try:
            import json

            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _cache_put(self, params: dict[str, Any], results: dict[str, Any]) -> None:
        path = self._cache_path(params)
        if path is None:
            return
        try:
            atomic_json(path, results)
        except (OSError, TypeError):
            return

    def _sanitize_error_message(self, message: str) -> str:
        """Redact SerpApi credentials from exception text before surfacing it."""
        sanitized = str(message)
        sanitized = re.sub(
            r"([?&]api_key=)[^&\s')]+",
            r"\1<redacted>",
            sanitized,
            flags=re.IGNORECASE,
        )
        if self.api_key:
            sanitized = sanitized.replace(self.api_key, "<redacted>")
        return sanitized

    def _build_search_callable(self):
        """Return the single verified, bounded SerpApi transport."""
        return self._search_via_http

    def _search_via_http(self, params: dict[str, Any]) -> dict[str, Any]:
        """Query SerpApi through the shared public-destination boundary."""
        request_params = dict(params)
        request_params["api_key"] = self.api_key

        response, _ = send_get(
            "https://serpapi.com/search.json?" + urlencode(request_params, doseq=True),
            timeout=self.timeout_seconds,
            verify=self.ssl_verify,
            gate=lambda url: urlsplit(url).scheme == "https"
            and urlsplit(url).hostname == "serpapi.com",
        )
        try:
            response.raise_for_status()
            return response.json()
        finally:
            response.close()

    @staticmethod
    def _build_search_params(
        seeker_input: SeekerInput,
        rendered_query: str,
    ) -> dict[str, Any]:
        """Build SerpApi params; ``search.params`` may not override reserved keys."""
        extra = seeker_input.params or {}
        reserved = RESERVED_SEARCH_PARAMS.intersection(extra)
        if reserved:
            msg = "SerpApi reserved parameters cannot be overridden: " + ", ".join(sorted(reserved))
            raise ValueError(msg)
        return {
            "engine": "google",
            **{str(key): value for key, value in extra.items()},
            "q": rendered_query,
            "num": seeker_input.max_results,
        }

    @staticmethod
    def _engine_redirects(serpapi_response: dict[str, Any], engine: str) -> int:
        """Count organic links on the search engine's own host (opaque redirect wrappers)."""
        metadata = serpapi_response.get("search_metadata")
        engine_url = metadata.get(f"{engine}_url") if isinstance(metadata, dict) else None
        host = url_host(engine_url) if isinstance(engine_url, str) else ""
        if not host:
            return 0
        return sum(
            1
            for result in serpapi_response.get("organic_results", [])
            if isinstance(result.get("link"), str) and url_host(result["link"]) == host
        )

    @staticmethod
    def _normalize_results(
        serpapi_response: dict[str, Any],
        query: str,
        engine: str,
    ) -> list[dict[str, Any]]:
        """Normalize organic then news results; ``source`` names the engine."""
        candidates: list[dict[str, Any]] = []
        organic_results = serpapi_response.get("organic_results", [])

        for idx, result in enumerate(organic_results):
            url = result.get("link")
            if not url or not SerpApiSeeker._is_valid_url(url):
                continue

            title = result.get("title", "")
            snippet = result.get("snippet", "")

            reasons = [
                f"SerpApi result rank {idx + 1} for query '{query}'",
            ]
            if snippet and len(snippet) > 0:
                reasons.append("Snippet match detected")

            candidate = {
                "url": canonical_url(url),
                "source": f"serpapi_{engine}",
                "title": title or None,
                "snippet": snippet or None,
                "reasons": reasons,
            }
            candidates.append(candidate)

        news_source = f"serpapi_{engine}"
        if not engine.endswith("_news"):
            news_source += "_news"
        candidates.extend(
            SerpApiSeeker._normalize_news_results(serpapi_response, query, news_source)
        )

        return candidates

    @staticmethod
    def _normalize_news_results(
        serpapi_response: dict[str, Any],
        query: str,
        source: str,
    ) -> list[dict[str, Any]]:
        """Normalize news_results, flattening stories; keep the date."""
        candidates: list[dict[str, Any]] = []
        news_results = serpapi_response.get("news_results", [])
        if not isinstance(news_results, list):
            return candidates

        # Flatten one level of nested stories (topic clusters).
        flattened: list[dict[str, Any]] = []
        for item in news_results:
            if not isinstance(item, dict):
                continue
            stories = item.get("stories")
            if isinstance(stories, list) and stories:
                flattened.extend(s for s in stories if isinstance(s, dict))
            else:
                flattened.append(item)

        for idx, result in enumerate(flattened):
            url = result.get("link")
            if not url or not SerpApiSeeker._is_valid_url(url):
                continue

            title = result.get("title", "")
            snippet = result.get("snippet", "")
            date = result.get("date")
            source_name = result.get("source")
            if isinstance(source_name, dict):
                source_name = source_name.get("name")

            reasons = [f"SerpApi news result rank {idx + 1} for query '{query}'"]
            if date:
                reasons.append(f"Published date: {date}")
            if source_name:
                reasons.append(f"Source: {source_name}")

            candidates.append(
                {
                    "url": canonical_url(url),
                    "source": source,
                    "title": title or None,
                    "snippet": snippet or None,
                    "published_date": date or None,
                    "reasons": reasons,
                }
            )

        return candidates

    @staticmethod
    def _is_valid_url(url: str | None) -> bool:
        """Validate URL format."""
        if not url or not isinstance(url, str):
            return False
        return bool(re.match(r"^https?://", url, re.IGNORECASE))

    def supports_provider(self, provider: str) -> bool:
        """Check if this connector supports the provider."""
        return provider.lower() in {"serpapi", "serpapi_google"}


def _interleave_by_rank(
    ranked_by_query: list[list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Merge per-query result lists rank by rank, keeping first URLs."""
    merged: dict[str, dict[str, Any]] = {}
    for rank_group in zip_longest(*ranked_by_query):
        for candidate in rank_group:
            if candidate is not None:
                merged.setdefault(candidate["url"], candidate)
    return list(merged.values())


def resolve_search_queries(seeker_input: SeekerInput) -> list[str]:
    """Render each template against the context; skip ones missing required tokens."""
    context = seeker_input.context or {}
    rendered: dict[str, None] = {}
    for template in seeker_input.queries:
        try:
            query = render_target_template(template, context)
        except ValueError:
            continue
        if query:
            rendered[query] = None
    return list(rendered)
