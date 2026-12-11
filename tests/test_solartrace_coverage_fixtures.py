from __future__ import annotations

from psweep.discovery.adaptive_search import coverage_goal_met
from psweep.discovery.document_reviewer import DocumentReviewer


COVERAGE = {
    "online_permitting_available": "Evidence that a permit application is submitted online.",
    "online_instant_permitting_available": (
        "An operating permit issuance pathway without prior staff review. "
        "An explicit all-pathway exclusion can be No. Same-day review, a missing "
        "registry row and coming-soon programs are not instant."
    ),
    "structural_stamp_from_professional_engineer_required": (
        "A required structural seal from a licensed engineer or architect."
    ),
    "electrical_stamp_from_licensed_electrician_required": (
        "A licensed electrician or electrical contractor requirement."
    ),
}

FIXTURES = {
    "san-diego": {
        "text": (
            "New residential roof-mounted PV projects designed per the template and "
            "building integrated photovoltaic shingles for single-family, duplex or "
            "townhouse roofs are self-issued with no plan review with the following "
            "limits/allowances."
        ),
        "coverage": {"online_instant_permitting_available"},
        "instant_value": "Yes",
    },
    "online-submission": {
        "text": "Submit these projects electronically through the online portal.",
        "coverage": {"online_permitting_available"},
        "instant_value": None,
    },
    "honolulu": {
        "text": (
            "If you land on a dark green box in the flowchart, your project qualifies "
            "for an instant online permit."
        ),
        "coverage": {"online_instant_permitting_available"},
        "instant_value": "Yes",
    },
    "honolulu-structural": {
        "text": (
            "Installations details onto existing roof structures in compliance with "
            "building code and verified by a structural engineer, licensed in the "
            "state of Hawaii, as required."
        ),
        "coverage": {"structural_stamp_from_professional_engineer_required"},
        "instant_value": None,
    },
    "licensed-electrician": {
        "text": (
            "An electrical work permit, filed by a NYC Licensed Electrician, must be "
            "obtained prior to performing any electrical work."
        ),
        "coverage": {"electrical_stamp_from_licensed_electrician_required"},
        "instant_value": None,
    },
    "pe-statute-not-electrician-controlled": {
        "text": (
            "Electrical plans must be prepared by a professional engineer under "
            "the state engineering statute."
        ),
        "coverage": set(),
        "instant_value": None,
    },
    "visalia-solarapp": {
        "text": "The permit will be auto-issued within a few seconds.",
        "coverage": {"online_instant_permitting_available"},
        "instant_value": "Yes (SolarAPP+)",
    },
    "symbium-controlled": {
        "text": (
            "Symbium issues the permit automatically after eligibility checks, "
            "without prior city staff plan review."
        ),
        "coverage": {"online_instant_permitting_available"},
        "instant_value": "Yes (Symbium)",
    },
    "explicit-all-pathway-no-controlled": {
        "text": (
            "The authority offers no automatic permit pathway; every residential "
            "PV application is reviewed by staff before issuance."
        ),
        "coverage": {"online_instant_permitting_available"},
        "instant_value": "No",
    },
    "same-day-review-controlled": {
        "text": "Eligible residential PV applications are reviewed by staff the same day.",
        "coverage": set(),
        "instant_value": None,
    },
    "phoenix": {
        "text": (
            "SolarAPP Eligibility:\n4. No battery storage\n"
            "No panel upgrades or derating (panel upgrades and derates may be permitted "
            "separately, which may allow the use of SolarAPP for the PV system)\n"
            "Print copy of issued permit to display at jobsite along with approved "
            "SolarAPP documents, three-line diagram and plot plan."
        ),
        "quote": "SolarAPP Eligibility:",
        "coverage": set(),
        "instant_value": None,
        "eligibility": {
            "online_instant_permitting_available_for_solar_with_storage": None,
            "online_instant_permitting_available_for_main_panel": None,
        },
    },
    "prince-georges": {
        "text": "Submit Solar/Photovoltaic design at the SolarAPP+ platform (Coming soon).",
        "coverage": set(),
        "instant_value": None,
    },
}


def _grade(quote: str, coverage: set[str]) -> dict:
    return {
        "is_primary": True,
        "relevance": 1.0,
        "doc_kind": "official permit instructions",
        "reason": "fixture",
        "evidence": {
            "identity_quote": quote,
            "content_quote": quote,
            "scope": {"value": "residential rooftop PV", "quote": quote},
            "claim_kind": {"value": "operative rule", "quote": quote},
            "source_date": None,
            "coverage": {label: {"quote": quote} for label in sorted(coverage)},
        },
    }


def test_offline_solartrace_fixtures_ground_instant_and_keep_eligibility_gated():
    reviewer = DocumentReviewer(
        document_description="Official residential PV permit instructions",
        coverage=COVERAGE,
    )
    goal_labels = set(COVERAGE)

    for fixture in FIXTURES.values():
        grade = _grade(fixture.get("quote", fixture["text"]), fixture["coverage"])
        reviewer._verify_evidence(grade, [fixture["text"]])
        assert fixture["coverage"] <= goal_labels
        assert not fixture.get("eligibility", {}).keys() & goal_labels
        assert fixture["instant_value"] in {
            "Yes (SolarAPP+)",
            "Yes (Symbium)",
            "Yes",
            "No",
            None,
        }

    assert "online_instant_permitting_available" in FIXTURES["san-diego"]["coverage"]
    assert "online_instant_permitting_available" in FIXTURES["honolulu"]["coverage"]
    assert set().union(*(fixture["coverage"] for fixture in FIXTURES.values())) == goal_labels
    assert FIXTURES["visalia-solarapp"]["instant_value"] == "Yes (SolarAPP+)"
    assert FIXTURES["symbium-controlled"]["instant_value"] == "Yes (Symbium)"
    assert FIXTURES["explicit-all-pathway-no-controlled"]["instant_value"] == "No"
    assert FIXTURES["same-day-review-controlled"]["instant_value"] is None
    assert FIXTURES["phoenix"]["coverage"] == set()
    assert FIXTURES["phoenix"]["instant_value"] is None
    assert all(value is None for value in FIXTURES["phoenix"]["eligibility"].values())
    assert not coverage_goal_met(FIXTURES["phoenix"]["coverage"], COVERAGE, 0.75)
    assert "online_instant_permitting_available" not in FIXTURES["prince-georges"]["coverage"]
    assert FIXTURES["prince-georges"]["instant_value"] is None
    assert not coverage_goal_met(
        FIXTURES["prince-georges"]["coverage"],
        COVERAGE,
        0.75,
    )
