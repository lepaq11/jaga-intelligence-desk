#!/usr/bin/env python3
"""Unit tests for claim grounding / anti-hallucination validation."""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from extract_claims import (  # noqa: E402
    apply_grounding_validation,
    normalize_claim,
    validate_claim_grounding,
)

DOBRZYCKI_QUOTE = (
    "Informacja stała się oficialną, że Robert Dobrzycki oficjalnie prezesem tymczasowym."
)
DOBRZYCKI_HALLUCINATED_CLAIM = (
    "Robert Dobrzycki został oficjalnie tymczasowym prezesem Jagiellonii Białystok."
)


def test_dobrzycki_jagiellonia_hallucination_flagged() -> None:
    raw = {
        "topic": "Prezes Jagiellonii",
        "claim": DOBRZYCKI_HALLUCINATED_CLAIM,
        "claim_type": "fact",
        "quote": DOBRZYCKI_QUOTE,
        "people": ["Robert Dobrzycki"],
        "clubs": ["Jagiellonia Białystok"],
        "confidence": "high",
        "importance_score": 7,
        "action": "article",
    }
    normalized = normalize_claim(raw)
    warning = validate_claim_grounding(
        normalized,
        segment_text=DOBRZYCKI_QUOTE,
        matched_terms=["Jaga"],
    )
    assert warning in (
        "ungrounded_jagiellonia_context",
        "person_role_not_supported_by_quote",
    ), warning

    validated = apply_grounding_validation(
        normalized,
        segment_text=DOBRZYCKI_QUOTE,
        matched_terms=["Jaga"],
    )
    assert validated.get("validation_warning") in (
        "ungrounded_jagiellonia_context",
        "person_role_not_supported_by_quote",
    )
    assert validated.get("status") == "needs_verification"
    assert validated.get("action") == "ignore"
    assert validated.get("confidence") == "low"
    assert "jagiellonii" in validated["claim"].lower()
    assert "jagiellon" not in DOBRZYCKI_QUOTE.lower()


def test_grounded_jaga_claim_passes() -> None:
    quote = (
        "W Jagiellonii Białystok potwierdzono, że Łukasz Masłowski zostaje dyrektorem sportowym."
    )
    raw = {
        "claim": "Łukasz Masłowski zostaje dyrektorem sportowym Jagiellonii.",
        "quote": quote,
        "people": ["Łukasz Masłowski"],
        "confidence": "medium",
        "importance_score": 6,
        "action": "tweet",
    }
    normalized = normalize_claim(raw)
    warning = validate_claim_grounding(normalized, segment_text=quote)
    assert warning is None


def main() -> int:
    test_dobrzycki_jagiellonia_hallucination_flagged()
    test_grounded_jaga_claim_passes()
    print("OK: claim grounding tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
