"""Crawl connector tests: network gating, browser rendering, and the shared BFS."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import requests
from psweep.discovery import network

from psweep.discovery.connectors import (
    DiggerInput,
    HttpDiggerConnector,
    resolve_digger_connector,
)
from psweep.discovery.connectors.digger import SeleniumDiggerConnector, crawl
from psweep.discovery.engine import DiscoveryEngine

from test_discovery_network_policy import Response


class FakeBrowser:
    """A navigation-only browser substitute with an observable final URL."""

    pages = {}
    navigations = []
    closed = False

    def __init__(self, **kwargs):
        self.options = kwargs
        self.current_url = ""

    def __enter__(self):
        self._start()
        return self

    def __exit__(self, *args):
        self.close()

    def _start(self):
        pass

    def fetch_html(self, url, **kwargs):
        self.navigations.append(url)
        final, html, links = self.pages[url]
        self.current_url = final
        self.links = links
        return html

    def current_links(self):
        return self.links

    def close(self):
        self.closed = True


def test_http_crawl_gates_children_without_filtering_hub_paths(monkeypatch):
    """Document include patterns cannot prevent visiting parent crawl hubs."""
    pages = {
        "https://county.gov/hub": '<a href="/allowed">Codes</a>'
        '<a href="/private">Private Codes</a>',
        "https://county.gov/allowed": '<a href="/doc.pdf">Document</a>',
    }
    calls = []
    waits = []
    checks = []

    def get(url, **kwargs):
        calls.append(url)
        return Response(url, text=pages[url])

    def gate(url):
        checks.append(url)
        return not url.endswith("/private")

    monkeypatch.setattr(network, "request_get", get)
    result = HttpDiggerConnector().discover(
        DiggerInput(
            sources=["https://county.gov/hub"],
            max_depth=3,
            max_pages=10,
            include_url_patterns=[r"\.pdf$"],
            extra_params={
                "request_gate": gate,
                "rate_limiter": SimpleNamespace(wait=lambda: waits.append(True)),
            },
        ),
    )
    assert calls == list(pages)
    assert "https://county.gov/private" in checks
    assert waits == [True, True]
    assert [artifact.url for artifact in result.artifacts] == ["https://county.gov/doc.pdf"]


def test_http_redirect_to_denied_url_is_not_followed(monkeypatch):
    """Source-page redirects use the crawl's network guard."""
    response = Response("https://county.gov/hub", status=302, location="/private")
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return response

    monkeypatch.setattr(network, "request_get", get)
    result = HttpDiggerConnector().discover(
        DiggerInput(
            sources=[response.url],
            max_depth=1,
            max_pages=5,
            extra_params={"request_gate": lambda url: not url.endswith("/private")},
        ),
    )
    assert result.artifacts == []
    assert calls == [response.url]
    assert response.closed


def test_http_fetch_keeps_return_shape_and_verified_tls(monkeypatch):
    """The HTML fetch contract remains text and attempt count."""
    response = Response("https://county.gov/hub", text="html")
    options = []

    def get(url, **kwargs):
        options.append(kwargs)
        return response

    monkeypatch.setattr(network, "request_get", get)
    assert HttpDiggerConnector()._fetch_html(
        url=response.url,
        timeout_seconds=6,
        ssl_verify=True,
        request_headers={"X-App": "value"},
        retry_config=(1, 0, 0),
    ) == ("html", 1)
    assert options[0]["verify"] is True
    assert options[0]["timeout"] == 6
    assert options[0]["headers"] == {"X-App": "value"}
    assert response.closed


def test_http_redirect_resolves_links_against_landing_page(monkeypatch):
    """Relative child links use the observed HTTP landing-page directory."""
    calls = []
    responses = [
        Response("https://county.gov/hub", status=302, location="/codes/index"),
        Response("https://county.gov/codes/index", text='<a href="doc.pdf">Doc</a>'),
    ]

    def get(url, **kwargs):
        calls.append(url)
        return responses[len(calls) - 1]

    monkeypatch.setattr(network, "request_get", get)
    result = HttpDiggerConnector().discover(
        DiggerInput(
            sources=["https://county.gov/hub"],
            max_depth=1,
            max_pages=5,
        ),
    )
    assert [artifact.url for artifact in result.artifacts] == ["https://county.gov/codes/doc.pdf"]
    assert all(response.closed for response in responses)


@pytest.mark.parametrize("connector", [HttpDiggerConnector, SeleniumDiggerConnector])
def test_render_navigation_is_gated_and_paced(monkeypatch, connector):
    """Both Selenium crawling and HTTP rendering gate each navigation."""
    hub = "https://county.gov/hub"
    child = "https://county.gov/child"
    monkeypatch.setattr(FakeBrowser, "navigations", [])
    monkeypatch.setattr(
        FakeBrowser,
        "pages",
        {
            hub: (
                hub,
                '<a href="/child">Codes</a>',
                [{"url": child, "text": "Codes"}],
            ),
            child: (
                child,
                '<a href="/doc.pdf">Doc</a>',
                [{"url": "https://county.gov/doc.pdf", "text": "Doc"}],
            ),
        },
    )
    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", FakeBrowser)
    monkeypatch.setattr(
        network,
        "request_get",
        lambda url, **_kwargs: Response(url, text="<app-root></app-root>"),
    )
    checks = []
    final_checks = []
    waits = []
    result = connector().discover(
        DiggerInput(
            sources=[hub],
            max_depth=3,
            max_pages=10,
            extra_params={
                "request_gate": checks.append,
                "response_url_gate": final_checks.append,
                "rate_limiter": SimpleNamespace(wait=lambda: waits.append(True)),
                "browser_escalation": True,
            },
        ),
    )
    assert FakeBrowser.navigations == [hub, child]
    assert checks.count(hub) >= 1
    assert checks.count(child) >= 1
    assert final_checks.count(hub) >= 1
    assert final_checks.count(child) >= 1
    assert len(waits) == (4 if connector is HttpDiggerConnector else 2)
    assert [artifact.url for artifact in result.artifacts] == ["https://county.gov/doc.pdf"]


@pytest.mark.parametrize("connector", [HttpDiggerConnector, SeleniumDiggerConnector])
def test_render_denied_final_url_discards_links(monkeypatch, connector):
    """Post-navigation checks reject documents from a denied landing page."""
    hub = "https://county.gov/hub"
    final = "https://outside.org/private"
    monkeypatch.setattr(FakeBrowser, "navigations", [])
    monkeypatch.setattr(
        FakeBrowser,
        "pages",
        {
            hub: (
                final,
                '<a href="https://county.gov/doc.pdf">Doc</a>',
                [{"url": "https://county.gov/doc.pdf", "text": "Doc"}],
            ),
        },
    )
    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", FakeBrowser)
    monkeypatch.setattr(
        network,
        "request_get",
        lambda url, **_kwargs: Response(url, text="<app-root></app-root>"),
    )
    result = connector().discover(
        DiggerInput(
            sources=[hub],
            max_depth=1,
            max_pages=5,
            extra_params={
                "request_gate": lambda url: url != final,
                "browser_escalation": True,
            },
        ),
    )
    assert FakeBrowser.navigations == [hub]
    assert result.artifacts == []


@pytest.mark.parametrize("connector", [HttpDiggerConnector, SeleniumDiggerConnector])
def test_strict_browser_policy_fails_before_navigation(monkeypatch, connector):
    """A strict boundary cannot claim to intercept browser subresources."""
    monkeypatch.setattr(FakeBrowser, "navigations", [])
    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", FakeBrowser)
    monkeypatch.setattr(
        network,
        "request_get",
        lambda url, **_kwargs: Response(url, text="<app-root></app-root>"),
    )
    with pytest.raises(RuntimeError, match=r"subresource|intercept"):
        connector().discover(
            DiggerInput(
                sources=["https://county.gov/hub"],
                max_depth=1,
                max_pages=5,
                extra_params={
                    "browser_policy_strict": True,
                    "browser_escalation": True,
                },
            ),
        )
    assert FakeBrowser.navigations == []


@pytest.mark.parametrize(
    "connector",
    [HttpDiggerConnector, SeleniumDiggerConnector],
)
def test_browser_gate_denies_before_each_navigation(monkeypatch, connector):
    """Denied child pages are not navigated, including render escalation."""
    hub = "https://county.gov/hub"
    child = "https://county.gov/private"
    monkeypatch.setattr(FakeBrowser, "navigations", [])
    monkeypatch.setattr(
        FakeBrowser,
        "pages",
        {
            hub: (
                hub,
                '<a href="/private">Codes</a>',
                [{"url": child, "text": "Codes"}],
            ),
        },
    )
    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", FakeBrowser)
    monkeypatch.setattr(
        network,
        "request_get",
        lambda url, **_kwargs: Response(url, text="<app-root></app-root>"),
    )
    result = connector().discover(
        DiggerInput(
            sources=[hub],
            max_depth=3,
            max_pages=10,
            extra_params={
                "request_gate": lambda url: url != child,
                "browser_escalation": True,
            },
        ),
    )
    assert FakeBrowser.navigations == [hub]
    assert result.artifacts == []


@pytest.mark.parametrize(
    ("escalation", "browser", "navigated", "found"),
    [
        (True, True, ["https://county.gov/hub"], ["https://county.gov/doc.pdf"]),
        (False, True, [], []),
        (True, False, [], []),
    ],
)
def test_refused_page_is_retried_through_the_browser(
    monkeypatch, escalation, browser, navigated, found
):
    """A 403 crawl page escalates like a JS shell; without a browser it stays a 403."""
    hub = "https://county.gov/hub"
    monkeypatch.setattr(FakeBrowser, "navigations", [])
    monkeypatch.setattr(
        FakeBrowser,
        "pages",
        {hub: (hub, '<a href="/doc.pdf">Doc</a>', [])},
    )
    if not browser:
        monkeypatch.setattr(FakeBrowser, "_start", lambda self: 1 / 0)
    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", FakeBrowser)
    monkeypatch.setattr(network, "request_get", lambda url, **_kwargs: Response(url, status=403))
    result = HttpDiggerConnector().discover(
        DiggerInput(
            sources=[hub],
            max_depth=1,
            max_pages=5,
            extra_params={"browser_escalation": escalation},
        ),
    )
    assert FakeBrowser.navigations == navigated
    assert [artifact.url for artifact in result.artifacts] == found
    assert result.incomplete_sources == set()


HUB = "https://county.gov/hub"
SITE = {
    HUB: [
        {"url": "https://county.gov/docs/a.pdf", "text": "Ordinance A"},
        {"url": "https://county.gov/showpublisheddocument/12", "text": "Permit"},
        {"url": "https://county.gov/codes", "text": "Codes"},
        {"url": "https://other.org/b.pdf", "text": "Outside"},
        {"url": "https://county.gov/home", "text": "Home"},
    ],
    "https://county.gov/codes": [
        {"url": "https://county.gov/codes/c.pdf", "text": "Chapter C"},
    ],
}


def _crawl(**overrides):
    fetched = []

    def fetch_links(url):
        fetched.append(url)
        return SITE.get(url)

    options = {"sources": [HUB], "max_depth": 2, "max_pages": 10}
    result = crawl(DiggerInput(**(options | overrides)), fetch_links, "test")
    return [a.url for a in result.artifacts], fetched, result.pages_fetched, result.artifacts


def test_max_depth_zero_fetches_nothing():
    urls, fetched, pages, _ = _crawl(max_depth=0)
    assert (urls, fetched, pages) == ([], [], 0)


def test_depth_one_fetches_only_sources():
    urls, fetched, _, _ = _crawl(max_depth=1)
    assert fetched == [HUB]
    assert urls == ["https://county.gov/docs/a.pdf"]


def test_depth_two_follows_pages_but_skips_navigation_links():
    urls, fetched, _, artifacts = _crawl(max_depth=2)
    assert fetched == [
        HUB,
        "https://county.gov/showpublisheddocument/12",
        "https://county.gov/codes",
    ]
    assert urls == ["https://county.gov/docs/a.pdf", "https://county.gov/codes/c.pdf"]
    assert {a.metadata["source_url"] for a in artifacts} == {HUB}


def _crawl_links(links, **overrides):
    fetched = []

    def fetch_links(url):
        fetched.append(url)
        return links if url == HUB else []

    options = {"sources": [HUB], "max_depth": 2, "max_pages": 10} | overrides
    result = crawl(DiggerInput(**options), fetch_links, "test")
    return [a.url for a in result.artifacts], fetched


def test_fragment_variants_are_one_link_and_self_links_are_ignored():
    urls, fetched = _crawl_links(
        [
            {"url": f"{HUB}#main-content", "text": "Main content"},
            {"url": f"{HUB}#comments", "text": "Comments"},
            {"url": "https://county.gov/rules.html#part-2", "text": "Part 2"},
            {"url": "https://county.gov/rules.html", "text": "Rules"},
            {"url": "https://county.gov/docs/a.pdf#page=3", "text": "Ordinance A"},
        ]
    )
    assert urls == ["https://county.gov/rules.html", "https://county.gov/docs/a.pdf"]
    assert fetched == [HUB]


def test_hash_routes_are_pages_not_anchors():
    app = "https://psc.example.gov/#!/"
    routes = {
        app: [
            {"url": "https://psc.example.gov/#!/filings", "text": "Rate filings"},
            {"url": "https://psc.example.gov/#/orders", "text": "Orders"},
            {"url": app, "text": "Home"},
            {"url": "https://psc.example.gov/#!", "text": "Open"},
            {"url": "https://psc.example.gov/#top", "text": "Top"},
        ],
        "https://psc.example.gov/#!/filings": [
            {"url": "https://psc.example.gov/files/tariff.pdf", "text": "Tariff"}
        ],
    }
    fetched = []

    def fetch_links(url):
        fetched.append(url)
        return routes.get(url, [])

    result = crawl(DiggerInput(sources=[app], max_depth=2, max_pages=10), fetch_links, "test")
    assert fetched == [
        app,
        "https://psc.example.gov/#!/filings",
        "https://psc.example.gov/#/orders",
    ]
    assert [a.url for a in result.artifacts] == ["https://psc.example.gov/files/tariff.pdf"]


def test_malformed_link_is_skipped_without_losing_the_page():
    malformed = "https://[ccpa-preferences]"
    html = f'<a href="{malformed}">Cookie settings</a><a href="/docs/fees.pdf">Fee schedule</a>'
    assert HttpDiggerConnector._extract_links(html, HUB) == [
        {"url": "https://county.gov/docs/fees.pdf", "text": "Fee schedule"}
    ]
    # Browser links arrive unresolved, so the shared crawl loop must skip them too.
    urls, _ = _crawl_links(
        [
            {"url": malformed, "text": "Cookie settings"},
            {"url": "https://county.gov/docs/fees.pdf", "text": "Fee schedule"},
        ]
    )
    assert urls == ["https://county.gov/docs/fees.pdf"]


@pytest.mark.parametrize(
    ("patterns", "expected"),
    [
        (
            None,
            [
                "https://county.gov/permits/solar.html",
                "https://county.gov/docs/order.pdf",
                "https://county.gov/docs/policy.pdf",
            ],
        ),
        (
            ["privacy"],
            ["https://county.gov/notices/privacy.html", "https://county.gov/docs/policy.pdf"],
        ),
    ],
)
def test_site_chrome_pages_are_not_kept_unless_link_text_patterns_ask(patterns, expected):
    urls, fetched = _crawl_links(
        [
            {"url": "https://county.gov/notices/terms.html", "text": "Terms of Use."},
            {"url": "https://county.gov/notices/privacy.html", "text": "Privacy Statement"},
            {"url": "https://county.gov/notices/copyright.html", "text": "Copyright © 2026 County"},
            {"url": "https://county.gov/contact", "text": "Contact us"},
            {"url": "https://county.gov/permits/solar.html", "text": "Solar permits"},
            {"url": "https://county.gov/docs/order.pdf", "text": "Order"},
            {"url": "https://county.gov/docs/policy.pdf", "text": "Privacy Policy"},
        ],
        include_link_text_patterns=patterns,
    )
    assert urls == expected
    assert "https://county.gov/contact" not in fetched


def test_shared_links_are_attributed_to_every_source_with_one_fetch():
    codes = "https://county.gov/codes"
    _urls, fetched, _, artifacts = _crawl(sources=[HUB, codes])
    pairs = {(a.url, a.metadata["source_url"]) for a in artifacts}
    assert {
        ("https://county.gov/codes/c.pdf", HUB),
        ("https://county.gov/codes/c.pdf", codes),
    } <= pairs
    assert fetched.count(codes) == 1


def test_unrestricted_crawl_stays_on_source_domains():
    urls, _, _, _ = _crawl(allowed_domains=["county.gov", "other.org"])
    assert "https://other.org/b.pdf" in urls
    assert "https://other.org/b.pdf" not in _crawl()[0]


def test_include_url_patterns_mark_extensionless_documents():
    urls, _, _, _ = _crawl(max_depth=1, include_url_patterns=["showpublisheddocument"])
    assert urls == ["https://county.gov/showpublisheddocument/12"]


def test_link_text_patterns_keep_matching_pages():
    urls, _, _, _ = _crawl(max_depth=1, include_link_text_patterns=["^codes$"])
    assert urls == ["https://county.gov/codes"]


LISTING = "https://county.gov/list"


def _paginated(page):
    links = [{"url": f"https://county.gov/item{page}", "text": f"Item {page}"}]
    if page < 5:
        nxt = f"{LISTING}?page={page + 1}"
        links += [{"url": nxt, "text": "Next"}, {"url": nxt, "text": ""}]
    return links


def _crawl_listing(**overrides):
    fetched = []

    def fetch_links(url):
        fetched.append(url)
        page = int(url.partition("?page=")[2] or 1)
        return _paginated(page)

    options = {
        "sources": [LISTING],
        "max_depth": 10,
        "max_pages": 10,
        "include_link_text_patterns": ["^next$"],
    } | overrides
    result = crawl(DiggerInput(**options), fetch_links, "test")
    return [a.url for a in result.artifacts], fetched, result


def test_link_text_patterns_follow_pagination_to_its_end():
    """Every matched page is saved and followed; nothing else is."""
    urls, fetched, result = _crawl_listing()
    pages = [f"{LISTING}?page={n}" for n in range(2, 6)]
    assert urls == pages
    assert fetched == [LISTING, *pages]
    assert {a.metadata["source_url"] for a in result.artifacts} == {LISTING}
    assert result.incomplete_sources == set()


def test_pagination_stops_at_depth_and_page_budgets():
    urls, fetched, result = _crawl_listing(max_depth=4)
    assert len(urls) == 4 and len(fetched) == 4
    assert result.incomplete_sources == set()
    urls, fetched, result = _crawl_listing(max_pages=2)
    assert len(fetched) == 2
    assert result.incomplete_sources == {LISTING}


def test_link_text_patterns_do_not_follow_unmatched_or_textless_links():
    _, fetched, _, _ = _crawl(max_depth=3, include_link_text_patterns=["^codes$"])
    assert fetched == [HUB, "https://county.gov/codes"]
    _, fetched, _, _ = _crawl(max_depth=3, include_link_text_patterns=["^nothing$"])
    assert fetched == [HUB]


def test_budgets_bound_pages_and_files():
    assert _crawl(max_pages=1)[1] == [HUB]
    assert _crawl(max_files=1)[0] == ["https://county.gov/docs/a.pdf"]


def _crawl_with_failures(failures, **overrides):
    def fetch_links(url):
        if url in failures:
            raise failures[url]
        return SITE.get(url)

    options = {"sources": [HUB], "max_depth": 2, "max_pages": 10} | overrides
    return crawl(DiggerInput(**options), fetch_links, "test")


def test_retryable_page_failure_leaves_source_incomplete():
    codes = "https://county.gov/codes"
    timeout = requests.exceptions.ConnectTimeout("timed out")
    result = _crawl_with_failures({codes: timeout}, sources=[HUB, codes])
    assert result.incomplete_sources == {HUB, codes}
    assert "https://county.gov/docs/a.pdf" in [a.url for a in result.artifacts]


def test_terminal_page_failure_completes_source():
    response = requests.Response()
    response.status_code = 404
    missing = requests.exceptions.HTTPError("404", response=response)
    result = _crawl_with_failures({"https://county.gov/codes": missing})
    assert result.incomplete_sources == set()


def test_exhausted_budgets_leave_sources_incomplete():
    assert crawl_incomplete(max_pages=1) == {HUB}
    assert crawl_incomplete(max_files=1) == {HUB}
    assert crawl_incomplete(max_files=3) == set()
    assert crawl_incomplete(max_depth=1, max_pages=1) == set()


def test_exact_file_budget_is_incomplete_only_if_a_wanted_link_remains():
    """Links after the last wanted one (navigation, other sites) cannot be cut off."""
    assert crawl_incomplete(max_depth=1, max_files=1) == set()
    pattern = ["docs|showpublisheddocument"]
    assert crawl_incomplete(max_depth=1, max_files=1, include_url_patterns=pattern) == {HUB}
    assert crawl_incomplete(max_depth=1, max_files=2, include_url_patterns=pattern) == set()


def test_budget_filled_by_an_unfollowed_page_is_incomplete():
    """A saved "Next" page that the file budget kept from being followed is unfinished."""
    _, fetched, result = _crawl_listing(max_files=1)
    assert fetched == [LISTING] and result.incomplete_sources == {LISTING}


def crawl_incomplete(**overrides):
    return _crawl_with_failures({}, **overrides).incomplete_sources


def test_document_sources_are_not_fetched():
    _, fetched, _, _ = _crawl(sources=["https://county.gov/docs/a.pdf"])
    assert fetched == []


def test_http_and_selenium_apply_identical_link_filters(monkeypatch):
    """Both providers feed the same ``crawl`` filters."""
    html = "".join(f'<a href="{link["url"]}">{link["text"]}</a>' for link in SITE[HUB])
    monkeypatch.setattr(network, "request_get", lambda url, **_k: Response(url, text=html))
    monkeypatch.setattr(FakeBrowser, "navigations", [])
    monkeypatch.setattr(FakeBrowser, "pages", {HUB: (HUB, html, SITE[HUB])})
    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", FakeBrowser)
    digger_input = {
        "sources": [HUB],
        "max_depth": 1,
        "max_pages": 5,
        "include_url_patterns": [r"\.pdf$|showpublisheddocument"],
    }
    http = HttpDiggerConnector().discover(DiggerInput(**digger_input))
    selenium = SeleniumDiggerConnector().discover(DiggerInput(**digger_input))
    expected = ["https://county.gov/docs/a.pdf", "https://county.gov/showpublisheddocument/12"]
    assert [a.url for a in http.artifacts] == [a.url for a in selenium.artifacts] == expected


def test_resolve_digger_connector():
    assert isinstance(resolve_digger_connector("http"), HttpDiggerConnector)
    assert isinstance(resolve_digger_connector("selenium"), SeleniumDiggerConnector)
    with pytest.raises(ValueError, match="Unsupported crawl provider"):
        resolve_digger_connector("browser")


@pytest.mark.parametrize("connector", [HttpDiggerConnector, SeleniumDiggerConnector])
def test_crawl_browser_sends_the_configured_user_agent(monkeypatch, connector):
    """Browser crawls identify with the same User-Agent as HTTP fetches."""
    hub = "https://county.gov/hub"
    opened = []

    class RecordingBrowser(FakeBrowser):
        pages = {hub: (hub, "<p>hub</p>", [])}
        navigations = []

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            opened.append(kwargs["request_headers"])

    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", RecordingBrowser)
    monkeypatch.setattr(
        network,
        "request_get",
        lambda url, **_kwargs: Response(url, text="<app-root></app-root>"),
    )
    connector().discover(
        DiggerInput(
            sources=[hub],
            max_depth=1,
            max_pages=1,
            extra_params={
                "request_headers": {"user-agent": "Operator/1"},
                "browser_escalation": True,
            },
        ),
    )
    assert len(opened) == 1
    assert {k.lower(): v for k, v in opened[0].items()}["user-agent"] == "Operator/1"


@pytest.fixture
def chrome_pair(tmp_path, monkeypatch):
    """Executable Chrome and ChromeDriver stand-ins whose ``--version`` output is faked."""
    import psweep.discovery.browser as browser_mod

    paths = {}
    for name in ("chrome", "chromedriver"):
        paths[name] = tmp_path / name
        paths[name].touch()
        paths[name].chmod(0o755)
    outputs = {
        "chrome": (0, "Google Chrome 159.0.8154.59 \n"),
        "chromedriver": (0, "ChromeDriver 159.0.8154.59 (feb46ee8)\n"),
    }

    def fake_run(argv, **_kwargs):
        result = outputs[next(n for n, p in paths.items() if str(p) == argv[0])]
        if isinstance(result, Exception):
            raise result
        code, stdout = result
        return browser_mod.subprocess.CompletedProcess(argv, code, stdout, "")

    monkeypatch.setattr(browser_mod.subprocess, "run", fake_run)
    monkeypatch.setenv("PSWEEP_CHROMEDRIVER", str(paths["chromedriver"]))
    return SimpleNamespace(paths=paths, outputs=outputs)


def test_chrome_service_binds_the_checked_driver(chrome_pair):
    import psweep.discovery.browser as browser_mod

    service = browser_mod._resolve_chrome_service(chrome_pair.paths["chrome"])

    assert service.path == str(chrome_pair.paths["chromedriver"])


def test_chrome_service_rejects_mismatched_major(chrome_pair):
    import psweep.discovery.browser as browser_mod

    chrome_pair.outputs["chromedriver"] = (0, "ChromeDriver 157.0.8103.78 (4b3d0dab)\n")

    with pytest.raises(
        browser_mod.BrowserUnavailableError, match=r"Chrome 159 .*ChromeDriver 157 .*differ"
    ):
        browser_mod._resolve_chrome_service(chrome_pair.paths["chrome"])


@pytest.mark.parametrize("driver", [None, "", "missing", "directory"])
def test_chrome_service_requires_an_installed_driver(chrome_pair, monkeypatch, tmp_path, driver):
    import psweep.discovery.browser as browser_mod

    (tmp_path / "directory").mkdir()
    if driver is None:
        monkeypatch.delenv("PSWEEP_CHROMEDRIVER")
    else:
        monkeypatch.setenv("PSWEEP_CHROMEDRIVER", str(tmp_path / driver) if driver else "")

    with pytest.raises(browser_mod.BrowserUnavailableError, match="PSWEEP_CHROMEDRIVER must name"):
        browser_mod._resolve_chrome_service(chrome_pair.paths["chrome"])


@pytest.mark.parametrize("failure", ["exit", "garbage", "timeout", "oserror"])
@pytest.mark.parametrize(
    ("product", "label"), [("chrome", "Chrome"), ("chromedriver", "ChromeDriver")]
)
def test_chrome_service_fails_closed_on_unreadable_version(chrome_pair, product, label, failure):
    import psweep.discovery.browser as browser_mod

    chrome_pair.outputs[product] = {
        "exit": (1, "ChromeDriver 159.0.1.2\n"),
        "garbage": (0, "libstdc++.so.6: GLIBCXX_3.4.29 not found\n"),
        "timeout": browser_mod.subprocess.TimeoutExpired("version", 5),
        "oserror": OSError("exec format error"),
    }[failure]

    with pytest.raises(
        browser_mod.BrowserUnavailableError, match=f"Cannot determine {label} version"
    ):
        browser_mod._resolve_chrome_service(chrome_pair.paths["chrome"])


@pytest.mark.parametrize(
    ("stdout", "major"),
    [
        ("Google Chrome 159.0.8154.59 \n", 159),
        ("Google Chrome for Testing 159.0.8154.59\n", 159),
        ("Chromium 134.0.6998.35 built on Debian GNU/Linux 12, running on Debian 12\n", 134),
        ("ChromeDriver 157.0.8103.78 (4b3d0dab)\n", 157),
    ],
)
def test_executable_major_reads_supported_version_formats(chrome_pair, stdout, major):
    import psweep.discovery.browser as browser_mod

    chrome_pair.outputs["chrome"] = (0, stdout)

    assert browser_mod._executable_major(chrome_pair.paths["chrome"], "Chrome") == major


def test_chrome_binary_resolution_is_hermetic_and_fails_closed(tmp_path, monkeypatch):
    import psweep.discovery.browser as browser_mod

    chrome = tmp_path / "chromium"
    chrome.touch()
    chrome.chmod(0o755)
    monkeypatch.setattr(browser_mod, "_MACOS_CHROME", ())
    monkeypatch.setattr(browser_mod.shutil, "which", lambda _name: None)
    with pytest.raises(browser_mod.BrowserUnavailableError, match="executable not found"):
        browser_mod._resolve_chrome_binary()

    monkeypatch.setattr(
        browser_mod.shutil, "which", lambda name: str(chrome) if name == "chromium" else None
    )
    assert browser_mod._resolve_chrome_binary() == chrome

    monkeypatch.setattr(browser_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(browser_mod, "_MACOS_CHROME", (str(chrome),))
    assert browser_mod._resolve_chrome_binary() == chrome


def test_browser_session_launches_the_checked_binary_and_driver(chrome_pair, monkeypatch):
    from selenium import webdriver

    import psweep.discovery.browser as browser_mod

    launched = {}

    class FakeChrome:
        def __init__(self, *, service, options):
            launched.update(service=service, options=options)

        def execute_cdp_cmd(self, *_args):
            return {}

        def set_page_load_timeout(self, _seconds):
            return None

    resolved = []
    monkeypatch.setenv("PSWEEP_BROWSER_ISOLATED", "1")
    monkeypatch.setattr(webdriver, "Chrome", FakeChrome)
    monkeypatch.setattr(
        browser_mod,
        "_resolve_chrome_binary",
        lambda: resolved.append("chrome") or chrome_pair.paths["chrome"],
    )

    browser_mod.BrowserSession()._start()

    assert resolved == ["chrome"]
    assert launched["options"].binary_location == str(chrome_pair.paths["chrome"])
    assert launched["service"].path == str(chrome_pair.paths["chromedriver"])


def test_browser_session_user_agent_follows_request_headers():
    from psweep.discovery.browser import BrowserSession
    from psweep.discovery.constants import USER_AGENT

    assert BrowserSession().user_agent == USER_AGENT
    session = BrowserSession(request_headers={"user-agent": "Operator/1"})
    assert session.user_agent == "Operator/1"


def test_download_browser_uses_resolved_request_headers(monkeypatch):
    from psweep.discovery.engine import DiscoveryRequest

    monkeypatch.setattr("psweep.discovery.browser.BrowserSession", FakeBrowser)
    session, _note = DiscoveryEngine._open_browser_for_download(
        DiscoveryRequest(domain="x", request_headers={"User-Agent": "Operator/1"})
    )
    assert session.options["request_headers"]["User-Agent"] == "Operator/1"


def test_open_browser_returns_none_when_unavailable(monkeypatch):
    import psweep.discovery.browser as browser_mod

    def _boom(self):
        raise browser_mod.BrowserUnavailableError("no chrome")

    monkeypatch.setattr(browser_mod.BrowserSession, "_start", _boom)
    from psweep.discovery.engine import DiscoveryRequest

    session, note = DiscoveryEngine._open_browser_for_download(DiscoveryRequest(domain="x"))
    assert session is None
    assert "unavailable" in note.lower()
