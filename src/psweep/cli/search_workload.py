"""Offline SerpApi workload bounds shared by the run and discover CLI plans."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace

from psweep.discovery.engine import DiscoveryEngine, DiscoveryRequest

_BOUND_NOTE = "Workload bounds, not a price estimate or a prediction of cache hits."


@dataclass(frozen=True)
class SearchWorkload:
    """Configured SerpApi workload and the cap that limits live attempts."""

    targets: int
    primary_queries: int
    fallback_queries_max: int
    recovery_queries_max: int
    max_attempts_per_query: int
    max_search_calls: int | None
    cache: str

    @property
    def uncapped_live_attempts_max(self) -> int:
        """Bound from queries and retries, before applying the optional cap."""
        queries = self.primary_queries + self.fallback_queries_max + self.recovery_queries_max
        return queries * self.max_attempts_per_query

    @property
    def live_attempts_max(self) -> int:
        """Maximum live attempts after applying the configured cap, if any."""
        if self.max_search_calls is None:
            return self.uncapped_live_attempts_max
        return min(self.max_search_calls, self.uncapped_live_attempts_max)

    @property
    def warning(self) -> str | None:
        """Flag caps that cannot cover one attempt per primary query on a cold cache."""
        if self.max_search_calls is not None and self.max_search_calls < self.primary_queries:
            warning = (
                "max_search_calls is below the primary query workload and may leave work pending."
            )
            if self.cache == "on":
                warning += " Cache hits may make the cap sufficient."
            return warning
        return None

    def payload(self) -> dict[str, object]:
        """Add workload diagnostics without changing the resolved-config payload."""
        return {
            **asdict(self),
            "uncapped_live_attempts_max": self.uncapped_live_attempts_max,
            "live_attempts_max": self.live_attempts_max,
            "warning": self.warning,
            "note": _BOUND_NOTE,
        }

    def rows(self) -> dict[str, str]:
        """Present the configured workload and effective ceiling in a CLI table."""
        if self.targets:
            scope = f"{self.targets} target{'s' if self.targets != 1 else ''}"
        else:
            scope = "shared search (no targets)"
        workload = f"SerpApi: {self.primary_queries} primary queries for {scope}"
        if self.fallback_queries_max:
            workload += f"; ≤{self.fallback_queries_max} conditional fallback"
        if self.recovery_queries_max:
            workload += f"; ≤{self.recovery_queries_max} conditional code-host recovery"
        if self.max_search_calls is None:
            cap = "omitted (bounded by query workload and retry policy)"
        else:
            cap = f"{self.max_search_calls} (explicit)"
            if self.live_attempts_max < self.uncapped_live_attempts_max:
                suffix = "s" if self.live_attempts_max != 1 else ""
                cap += f"; at most {self.live_attempts_max} live attempt{suffix}"
        rows = {
            "Search": workload,
            "Search attempts": (
                f"≤{self.uncapped_live_attempts_max} live attempts before cache/checkpoint reuse "
                f"(up to {self.max_attempts_per_query} attempts/query)"
            ),
            "Search budget": f"max_search_calls: {cap}; cache {self.cache}. {_BOUND_NOTE}",
        }
        if warning := self.warning:
            rows["Search warning"] = warning
        return rows


def plan_search_workload(request: DiscoveryRequest) -> SearchWorkload:
    """Count rendered per-owner queries without looking up caches or checkpoints."""
    from psweep.discovery.connectors.serpapi_seeker import resolve_search_queries

    primary = fallback = 0
    # Adaptive dry runs skip seeker work altogether; ordinary dry runs do not.
    skip_search = request.dry_run and bool(request.fallback_queries)
    fallback_request = (
        replace(request, queries=request.fallback_queries)
        if request.fallback_queries and not request.dry_run
        else None
    )
    owners = [] if skip_search else request.targets or [None]
    for target in owners:
        # Use the engine's actual scalar context and per-row override policy.
        first = DiscoveryEngine._seeker_input(request, target)  # noqa: SLF001
        rendered = set(resolve_search_queries(first))
        primary += len(rendered)
        if fallback_request is not None and target is not None:
            # Fallback does not inherit the row's primary query override and
            # skips any rendered query already planned for that owner.
            fallback_target = {key: value for key, value in target.items() if key != "query"}
            second = DiscoveryEngine._seeker_input(fallback_request, fallback_target)  # noqa: SLF001
            fallback += len(set(resolve_search_queries(second)) - rendered)

    targets = len(request.targets or [])
    # One site-scoped query per weak target with a matching candidate; the
    # matching candidates are not known offline.
    recovery = (
        targets
        if not request.dry_run
        and not request.fallback_queries
        and request.document_review
        and (request.document_classifier or {}).get("nice_to_have_keywords")
        and DiscoveryEngine._code_host_domains(request)  # noqa: SLF001
        else 0
    )
    cache = "off"
    if request.seeker_cache or request.fallback_queries:
        cache = "bypassed (--fresh)" if request.fresh and not request.dry_run else "on"
    return SearchWorkload(
        targets=targets,
        primary_queries=primary,
        fallback_queries_max=fallback,
        recovery_queries_max=recovery,
        max_attempts_per_query=request.retry_max_attempts,
        max_search_calls=request.max_search_calls,
        cache=cache,
    )
