#!/usr/bin/env python3
"""People.yaml-driven matching and grounding rules (Kucharski / former Masłowski)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from extract_claims import validate_claim_grounding  # noqa: E402
from people_config import (  # noqa: E402
    decision_makers_prompt_list,
    load_people,
    tweet_role_whitelist,
)
from term_disambiguation import (  # noqa: E402
    JAGA_DISAMBIGUATION_STEMS,
    score_jaga_segment,
)


def test_people_yaml_loads_kucharski_and_former_maslowski() -> None:
    people = load_people()
    names = {p.full_name for p in people}
    assert "Radosław Kucharski" in names
    assert "Jakub Kucharski" in names
    assert "Łukasz Masłowski" in names
    mas = next(p for p in people if p.full_name.startswith("Łukasz"))
    assert mas.status == "former"
    assert mas.club.lower().startswith("widzew")
    rado = next(p for p in people if p.full_name.startswith("Radosław"))
    assert rado.status == "current"
    assert "dyrektor" in rado.role.lower()
    assert "maslow" not in JAGA_DISAMBIGUATION_STEMS
    assert "masłow" not in JAGA_DISAMBIGUATION_STEMS


def test_maslowski_alone_not_jaga_related() -> None:
    is_jaga, info, score = score_jaga_segment(
        "Łukasz Masłowski mówił o Widzewie i transferach w Łodzi.",
        ["Masłowski", "Łukasz Masłowski", "transfer"],
    )
    assert is_jaga == 0
    assert score == 0
    assert info["strong"] == []


def test_radoslaw_kucharski_strong() -> None:
    is_jaga, info, _ = score_jaga_segment(
        "Radosław Kucharski zapowiada spokojne okienko transferowe.",
        ["Radosław Kucharski", "Kucharski", "transfer"],
    )
    assert is_jaga == 1
    assert any("Kucharski" in t for t in info["strong"])


def test_bare_kucharski_weak_without_context() -> None:
    is_jaga, info, _ = score_jaga_segment(
        "Kucharski komentował sytuację w lidze.",
        ["Kucharski"],
    )
    assert is_jaga == 0
    assert "Kucharski" in info["weak"] or info["weak"] == ["Kucharski"]


def test_cezary_kucharski_not_jaga() -> None:
    is_jaga, info, _ = score_jaga_segment(
        "Cezary Kucharski z Legii mówił o rynku i o Wiśle Płock.",
        ["Kucharski", "Legia"],
    )
    assert is_jaga == 0, info
    assert info["strong"] == []


def test_tweet_whitelist_excludes_maslowski_director() -> None:
    wl = tweet_role_whitelist()
    assert "dyrektor jagiellonii" in wl.get("radoslaw kucharski", [])
    # Shared bare surname must not carry any role.
    assert "kucharski" not in wl
    assert "kucharskiego" not in wl
    for name, roles in wl.items():
        if "masłowski" in name or "maslowski" in name:
            assert "dyrektor jagiellonii" not in roles


def test_decision_makers_prompt_has_current_not_maslowski() -> None:
    listing = decision_makers_prompt_list()
    assert "Kucharski" in listing or "Radosław" in listing
    assert "Masłowski" not in listing


def test_former_role_grounding_warnings() -> None:
    bad_quote = (
        "W studiu powiedziano wprost, że dyrektor Jagiellonii Łukasz Masłowski "
        "nadal prowadzi negocjacje w Białymstoku przed okienkiem."
    )
    bad = {
        "claim": "Dyrektor Jagiellonii Łukasz Masłowski prowadzi negocjacje.",
        "quote": bad_quote,
        "people": ["Łukasz Masłowski"],
    }
    assert validate_claim_grounding(bad, segment_text=bad_quote) == "former_person_jaga_role"

    ok_quote = (
        "Przypomnijmy kontekst: były dyrektor Jagiellonii Łukasz Masłowski, dziś w Widzewie, "
        "wcześniej budował pion sportowy i odpowiadał za skauting w Białymstoku."
    )
    ok = {
        "claim": "Były dyrektor Jagiellonii Łukasz Masłowski, dziś w Widzewie, budował pion.",
        "quote": ok_quote,
        "people": ["Łukasz Masłowski"],
    }
    assert validate_claim_grounding(ok, segment_text=ok_quote) is None
