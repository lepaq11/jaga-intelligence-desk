"""Disambiguation for ambiguous person surnames in watch-term matching."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_POLISH_FOLD = str.maketrans(
    {
        "ą": "a",
        "ć": "c",
        "ę": "e",
        "ł": "l",
        "ń": "n",
        "ó": "o",
        "ś": "s",
        "ź": "z",
        "ż": "z",
    }
)

AMBIGUOUS_SURNAME_WARNING = "Ambiguous surname match — requires Jaga context."

HIGH_RELEVANCE_TERMS = {
    "jagiellonia",
    "jagiellonii",
    "jagiellonią",
    "jaga",
    "białystok",
    "bialystok",
}

OPERATIONAL_TERM_WEIGHTS: dict[str, int] = {
    "dyrektor sportowy": 4,
    "pion sportowy": 4,
    "siemieniec": 3,
    "płatek": 3,
    "platek": 3,
    "prezes": 3,
    "zarząd": 3,
    "zarzad": 3,
    "rada nadzorcza": 3,
    "budżet": 3,
    "budzet": 3,
    "okienko transferowe": 3,
    "skauting": 3,
    "transfer": 3,
    "białostocki": 3,
}

JAGA_DISAMBIGUATION_CONTEXT = (
    "Jagiellonia",
    "Jagiellonii",
    "Jagiellonią",
    "Jagiellonię",
    "Jaga",
    "Białystok",
    "Bialystok",
    "Białymstoku",
    "białostocki",
    "Masłowski",
    "Maslowski",
    "Łukasz Masłowski",
    "Lukasz Maslowski",
    "dyrektor sportowy",
    "pion sportowy",
    "prezes",
    "zarząd",
    "zarzad",
    "rada nadzorcza",
    "skauting",
    "okienko transferowe",
    "budżet",
    "transfer",
)

NEGATIVE_DISAMBIGUATION_CONTEXT = (
    "Legia",
    "reprezentacja",
    "kadra",
    "piłkarz",
    "pilkarz",
    "Fenerbahce",
    "Sebastian",
)

JAGA_DISAMBIGUATION_STEMS = ("jagiellon", "bialyst", "maslow")

MIN_STRONG_CONTEXT_SCORE = 5


@dataclass(frozen=True)
class AmbiguousPersonTerm:
    """Bare surname labels and optional full-name anchors."""

    bare_labels: tuple[str, ...]
    full_names: tuple[str, ...] = ()
    bare_weight: int = 1


AMBIGUOUS_PERSON_TERMS: tuple[AmbiguousPersonTerm, ...] = (
    AmbiguousPersonTerm(
        ("Szymański", "Szymanski"),
        ("Maciej Szymański", "Maciej Szymanski"),
        bare_weight=1,
    ),
    AmbiguousPersonTerm(
        ("Masłowski", "Maslowski"),
        ("Łukasz Masłowski", "Lukasz Maslowski"),
        bare_weight=1,
    ),
    AmbiguousPersonTerm(("Siemieniec",), ("Adrian Siemieniec",), bare_weight=1),
    AmbiguousPersonTerm(("Płatek", "Platek"), bare_weight=1),
    AmbiguousPersonTerm(("Wojtuszek",), bare_weight=1),
    AmbiguousPersonTerm(("Mazurek",), bare_weight=1),
    AmbiguousPersonTerm(("Abramowicz",), bare_weight=1),
    AmbiguousPersonTerm(("Imaz",), bare_weight=1),
    AmbiguousPersonTerm(("Romanczuk",), bare_weight=1),
    AmbiguousPersonTerm(("Szmyt",), bare_weight=1),
    AmbiguousPersonTerm(("Vital",), bare_weight=1),
    AmbiguousPersonTerm(("Perchel",), bare_weight=1),
)


def _fold(text: str) -> str:
    return (text or "").lower().translate(_POLISH_FOLD)


def fold_polish(text: str) -> str:
    return _fold(text)


def normalize_for_compare(text: str) -> str:
    text = (text or "").lower().replace("\xa0", " ")
    text = re.sub(r"^[\s.,;:!?…]+|[\s.,;:!?…]+$", "", text)
    return re.sub(r"\s+", " ", text).strip()


_AMBIGUOUS_BARE_KEYS: dict[str, AmbiguousPersonTerm] = {
    normalize_for_compare(label): entry
    for entry in AMBIGUOUS_PERSON_TERMS
    for label in entry.bare_labels
}


def term_in_text(term: str, text: str) -> bool:
    norm_text = fold_polish(text)
    norm_term = fold_polish(term.strip())
    if not norm_term:
        return False
    pattern = r"(?<!\w)" + re.escape(norm_term) + r"(?!\w)"
    if re.search(pattern, norm_text):
        return True
    if len(norm_term) >= 5 and norm_term in norm_text:
        return True
    return False


def stem_in_text(stem: str, text: str) -> bool:
    norm_stem = fold_polish(stem.strip())
    if len(norm_stem) < 4:
        return False
    return norm_stem in fold_polish(text)


def ambiguous_entry_for_term(term: str) -> AmbiguousPersonTerm | None:
    return _AMBIGUOUS_BARE_KEYS.get(normalize_for_compare(term))


def is_ambiguous_bare_label(term: str) -> bool:
    return ambiguous_entry_for_term(term) is not None


def has_negative_disambiguation_context(text: str) -> bool:
    return any(term_in_text(term, text) for term in NEGATIVE_DISAMBIGUATION_CONTEXT)


def has_jaga_disambiguation_context(
    text: str,
    watch_stems: list[str] | None = None,
) -> bool:
    for ctx in JAGA_DISAMBIGUATION_CONTEXT:
        if term_in_text(ctx, text):
            return True
    for stem in JAGA_DISAMBIGUATION_STEMS:
        if stem_in_text(stem, text):
            return True
    if watch_stems:
        for stem in watch_stems:
            if stem_in_text(stem, text) and fold_polish(stem) in JAGA_DISAMBIGUATION_STEMS:
                return True
    return False


def term_weight(term: str) -> int:
    key = normalize_for_compare(term)
    if key in OPERATIONAL_TERM_WEIGHTS:
        return OPERATIONAL_TERM_WEIGHTS[key]
    if key in HIGH_RELEVANCE_TERMS:
        return 3
    return 2


def _match_ambiguous_person(
    text: str,
    entry: AmbiguousPersonTerm,
    *,
    negative: bool,
    jaga_ctx: bool,
) -> tuple[list[str], list[str], int]:
    """Return (strong_matches, weak_matches, score_delta)."""
    if not any(term_in_text(label, text) for label in entry.bare_labels):
        return [], [], 0

    if negative and not jaga_ctx:
        return [], [], 0

    for full_name in entry.full_names:
        if term_in_text(full_name, text):
            return [full_name], [], MIN_STRONG_CONTEXT_SCORE

    if jaga_ctx:
        label = entry.bare_labels[0]
        return [label], [], MIN_STRONG_CONTEXT_SCORE

    return [], entry.bare_labels[:1], entry.bare_weight


def score_jaga_segment(
    text: str,
    watch_terms: list[str],
    watch_stems: list[str] | None = None,
) -> tuple[int, list[str], int]:
    """Return (is_jaga_related, matched_terms, relevance_score)."""
    negative = has_negative_disambiguation_context(text)
    jaga_ctx = has_jaga_disambiguation_context(text, watch_stems)
    strong: list[str] = []
    weak: list[str] = []
    score = 0
    handled_ambiguous: set[str] = set()

    for entry in AMBIGUOUS_PERSON_TERMS:
        s, w, delta = _match_ambiguous_person(
            text, entry, negative=negative, jaga_ctx=jaga_ctx
        )
        if not s and not w:
            continue
        for label in entry.bare_labels:
            handled_ambiguous.add(normalize_for_compare(label))
        strong.extend(s)
        weak.extend(w)
        score += delta

    for term in watch_terms:
        key = normalize_for_compare(term)
        if key in handled_ambiguous or ambiguous_entry_for_term(term):
            continue
        if not term_in_text(term, text):
            continue
        strong.append(term)
        score += term_weight(term)

    if watch_stems:
        for stem in watch_stems:
            if stem_in_text(stem, text) and stem not in strong and stem not in weak:
                strong.append(stem)
                score += term_weight(stem)

    matched = strong + weak
    is_jaga = 1 if strong else 0
    return is_jaga, matched, min(score, 10)


def has_jaga_watch_terms(
    text: str,
    watch_terms: list[str],
    watch_stems: list[str] | None = None,
) -> bool:
    is_jaga, _, _ = score_jaga_segment(text, watch_terms, watch_stems)
    return bool(is_jaga)


def debug_term_match(term: str, text: str) -> tuple[bool, str | None]:
    """Return (matched, optional_warning) for debug transcript search."""
    if not _debug_term_matches_literal(term, text):
        return False, None

    entry = ambiguous_entry_for_term(term)
    if entry is None:
        folded = fold_polish(term)
        for amb in AMBIGUOUS_PERSON_TERMS:
            if any(folded == fold_polish(label) or fold_polish(label) in folded for label in amb.bare_labels):
                if any(term_in_text(label, text) for label in amb.bare_labels):
                    entry = amb
                    break

    if entry is None:
        return True, None

    if any(term_in_text(fn, text) for fn in entry.full_names):
        return True, None

    negative = has_negative_disambiguation_context(text)
    jaga_ctx = has_jaga_disambiguation_context(text)
    if jaga_ctx and not negative:
        return True, None
    return True, AMBIGUOUS_SURNAME_WARNING


def _debug_term_matches_literal(term: str, text: str) -> bool:
    folded_text = fold_polish(text)
    folded_term = fold_polish(term.strip())
    if not folded_term:
        return False
    if len(folded_term) >= 4:
        return folded_term in folded_text
    pattern = r"(?<!\w)" + re.escape(folded_term) + r"(?!\w)"
    return re.search(pattern, folded_text) is not None


def segment_has_strong_operational_terms(segment: dict[str, Any]) -> bool:
    """True when segment text warrants a no_claims note (disambiguation-aware)."""
    text = segment.get("text") or ""
    matched_raw = segment.get("matched_terms")
    if matched_raw:
        try:
            import json

            parsed = json.loads(matched_raw) if isinstance(matched_raw, str) else matched_raw
            if isinstance(parsed, list):
                text = f"{text} {' '.join(str(t) for t in parsed)}"
        except (json.JSONDecodeError, TypeError):
            text = f"{text} {matched_raw}"

    is_jaga, strong, _ = score_jaga_segment(text, list(JAGA_DISAMBIGUATION_CONTEXT), [])
    if not is_jaga:
        return False
    folded = fold_polish(text)
    for key in OPERATIONAL_TERM_WEIGHTS:
        if key in folded:
            return True
    for entry in AMBIGUOUS_PERSON_TERMS:
        if any(term_in_text(fn, text) for fn in entry.full_names):
            return True
        if any(m in strong for m in entry.bare_labels) and has_jaga_disambiguation_context(text):
            return True
    return False
