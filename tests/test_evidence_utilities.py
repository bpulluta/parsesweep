"""Grounding cannot bridge sampled windows or accept invented quotation text."""

import pytest

from psweep.utils.evidence import normalize, quote_in_segments, quote_present


@pytest.mark.parametrize(
    "quote,present",
    [
        ("Alpha opened in 2024", True),
        ("Alpha ... 2024", True),
        ("Alpha opened in 1900", False),
        ("", False),
        (None, False),
    ],
)
def test_source_quote_normalization(quote, present):
    assert quote_present(quote, "Alpha opened in 2024.") is present


def test_quotes_do_not_join_unrelated_sample_segments():
    segments = ["Alpha was commissioned", "A different site opened in 2024"]
    assert not quote_in_segments("Alpha was commissioned ... opened in 2024", segments)
    assert quote_in_segments("A different site opened in 2024", segments)


def test_source_normalization_preserves_shared_roster_semantics():
    assert normalize("Álpha­, County") == "alpha county"
    assert quote_present("metering charges", "meter-\ning charges")


def test_numeric_range_linebreak_never_creates_a_new_number():
    source = "Capacity 5-\n10 MW"
    assert not quote_present("Capacity 510 MW", source)
    assert not quote_in_segments("Capacity 510 MW", [source])
    assert quote_present("Capacity 5-10 MW", source)
    assert quote_present("multi-year target", "multi-\nyear target")


def test_a_quote_may_skip_margin_line_and_page_numbers_but_no_other_text():
    source = (
        "the results of the \r\n35 \r\nshadow flicker modeling\n564\n22 \ndecom-\n36\nmissioning"
    )
    assert quote_present("results of the shadow flicker modeling", source, elide=False)
    assert quote_present("flicker modeling decommissioning", source, elide=False)
    assert quote_present("results of the 35 shadow", source, elide=False)
    assert not quote_present("the results of the modeling", source, elide=False)
    assert not quote_present("permit fee due", "permit fee\n245 USD\ndue", elide=False)
    assert not quote_present("permit fee due", "permit fee\n24500\ndue", elide=False)


@pytest.mark.parametrize(
    ("quote", "source"),
    [
        ("Capacity 5 MW", "Capacity 5-\n10\nMW"),
        ("Capacity 5 MW", "Capacity 5 \u2013\r\n10\r\nMW"),
        ("Capacity 5 MW", "Capacity 5/\n10\nMW"),
        ("setback of 1 feet", "setback of 1,\n500\nfeet"),
        ("setback of 1 feet", "setback of 1'\n000\nfeet"),
        ("rate of 2 per kWh", "rate of 2.\n25\nper kWh"),
        ("Permit fee $300", "Permit fee\n150\n$300 commercial"),
    ],
)
def test_a_number_line_next_to_a_numeral_is_never_skipped(quote, source):
    assert not quote_present(quote, source, elide=False)
