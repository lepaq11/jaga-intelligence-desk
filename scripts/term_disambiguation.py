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

STRONG_JAGA_TERMS = {
    "jagiellonia",
    "jagiellonii",
    "jagiellonią",
    "jagiellonię",
    "jaga",
    "białystok",
    "bialystok",
    "białostocki",
    "jagielloński",
    "jagiellońska",
    "białymstoku",
}

PEOPLE_JAGA_TERMS = {
    "siemieniec",
    "masłowski",
    "maslowski",
    "pululu",
    "imaz",
    "romanczuk",
    "wdowik",
}

WEAK_CONTEXT_TERMS = {
    "transfer",
    "transfery",
    "transferowy",
    "pion transferowy",
    "dyrektor sportowy",
    "okno transferowe",
    "okienko transferowe",
    "pion sportowy",
    "prezes",
    "zarząd",
    "zarzad",
    "rada nadzorcza",
    "budżet",
    "budzet",
    "skauting",
    "wojtuszek",
    "mazurek",
    "abramowicz",
    "szmyt",
    "vital",
    "perchel",
}

HIGH_RELEVANCE_TERMS = STRONG_JAGA_TERMS
OPERATIONAL_TERM_WEIGHTS = {k: 1 for k in WEAK_CONTEXT_TERMS}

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
) -> tuple[int, dict[str, Any], int]:
    """Return (is_jaga_related, matched_info_dict, relevance_score)."""
    negative = has_negative_disambiguation_context(text)
    jaga_ctx = has_jaga_disambiguation_context(text, watch_stems)
    
    strong_hits: list[str] = []
    weak_hits: list[str] = []
    handled_ambiguous: set[str] = set()

    for entry in AMBIGUOUS_PERSON_TERMS:
        if any(term_in_text(label, text) for label in entry.bare_labels):
            for label in entry.bare_labels:
                handled_ambiguous.add(normalize_for_compare(label))
            if negative and not jaga_ctx:
                continue
            if jaga_ctx:
                strong_hits.append(entry.bare_labels[0])
            else:
                weak_hits.append(entry.bare_labels[0])

    for term in watch_terms:
        key = normalize_for_compare(term)
        if key in handled_ambiguous or ambiguous_entry_for_term(term):
            continue
        if not term_in_text(term, text):
            continue
        
        if key in STRONG_JAGA_TERMS or key in PEOPLE_JAGA_TERMS:
            strong_hits.append(term)
        elif key in WEAK_CONTEXT_TERMS:
            weak_hits.append(term)
        else:
            is_strong = False
            for st in STRONG_JAGA_TERMS:
                if st in key or key in st:
                    is_strong = True
                    break
            for pt in PEOPLE_JAGA_TERMS:
                if pt in key or key in pt:
                    is_strong = True
                    break
            if is_strong:
                strong_hits.append(term)
            else:
                weak_hits.append(term)

    if watch_stems:
        for stem in watch_stems:
            if stem_in_text(stem, text):
                folded_stem = fold_polish(stem)
                is_strong_stem = False
                for st in STRONG_JAGA_TERMS:
                    if folded_stem in st or st in folded_stem:
                        is_strong_stem = True
                        break
                for pt in PEOPLE_JAGA_TERMS:
                    if folded_stem in pt or pt in folded_stem:
                        is_strong_stem = True
                        break
                if is_strong_stem:
                    if stem not in strong_hits:
                        strong_hits.append(stem)
                else:
                    if stem not in weak_hits:
                        weak_hits.append(stem)

    strong_hits = list(dict.fromkeys(strong_hits))
    weak_hits = list(dict.fromkeys(weak_hits))
    weak_hits = [w for w in weak_hits if w not in strong_hits]

    is_jaga = 1 if len(strong_hits) > 0 else 0
    score = 0
    if is_jaga:
        for term in strong_hits:
            score += term_weight(term)
        for term in weak_hits:
            score += term_weight(term)
        score = max(score, MIN_STRONG_CONTEXT_SCORE)
    else:
        score = 0

    score = min(score, 10)
    
    if is_jaga:
        reason = f"Segment classified as Jaga-related because it contains strong Jaga/people terms: {', '.join(strong_hits)}."
        if weak_hits:
            reason += f" Weak context terms also matched: {', '.join(weak_hits)}."
    else:
        reason = "Segment not Jaga-related (contains no strong Jaga or people terms)."

    matched_info = {
        "strong": strong_hits,
        "weak": weak_hits,
        "reason": reason
    }
    return is_jaga, matched_info, score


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
            elif isinstance(parsed, dict):
                all_terms = []
                if "strong" in parsed:
                    all_terms.extend(parsed["strong"])
                if "weak" in parsed:
                    all_terms.extend(parsed["weak"])
                text = f"{text} {' '.join(str(t) for t in all_terms)}"
        except (json.JSONDecodeError, TypeError):
            text = f"{text} {matched_raw}"

    is_jaga, matched_info, _ = score_jaga_segment(text, list(JAGA_DISAMBIGUATION_CONTEXT), [])
    if not is_jaga:
        return False
    strong = matched_info.get("strong", []) if isinstance(matched_info, dict) else matched_info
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
