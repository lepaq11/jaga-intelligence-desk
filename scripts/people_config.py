"""Load club people from config/people.yaml (single source of truth)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from common import CONFIG_DIR, load_yaml

PEOPLE_CONFIG_PATH = CONFIG_DIR / "people.yaml"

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


def _fold(text: str) -> str:
    return (text or "").lower().translate(_POLISH_FOLD)


def _norm(text: str) -> str:
    text = _fold(text).replace("\xa0", " ")
    text = re.sub(r"^[\s.,;:!?…]+|[\s.,;:!?…]+$", "", text)
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True)
class Person:
    full_name: str
    aliases: tuple[str, ...]
    role: str
    club: str
    status: str  # current | former
    ambiguous_surname: bool
    active_from: str | None = None
    negative_context: tuple[str, ...] = ()

    @property
    def all_labels(self) -> tuple[str, ...]:
        labels = [self.full_name, *self.aliases]
        return tuple(dict.fromkeys(x for x in labels if x and str(x).strip()))

    @property
    def surname(self) -> str:
        parts = self.full_name.strip().split()
        return parts[-1] if parts else self.full_name

    @property
    def bare_labels(self) -> tuple[str, ...]:
        """Single-token aliases + surname (for ambiguous matching)."""
        out: list[str] = [self.surname]
        for a in self.aliases:
            toks = a.strip().split()
            if len(toks) == 1:
                out.append(toks[0])
        return tuple(dict.fromkeys(out))

    @property
    def full_name_labels(self) -> tuple[str, ...]:
        """Multi-word identity strings (full name + multi-word aliases)."""
        out: list[str] = [self.full_name]
        for a in self.aliases:
            if len(a.strip().split()) >= 2:
                out.append(a.strip())
        return tuple(dict.fromkeys(out))


@dataclass(frozen=True)
class AmbiguousSurnameGroup:
    bare_labels: tuple[str, ...]
    full_names: tuple[str, ...]
    negative_context: tuple[str, ...] = ()
    bare_weight: int = 1


_ROLE_KEY_MAP = (
    (re.compile(r"dyrektor", re.I), "dyrektor jagiellonii"),
    (re.compile(r"trener|szkoleniowiec", re.I), "trener jagiellonii"),
    (re.compile(r"prezes", re.I), "prezes jagiellonii"),
    (re.compile(r"zawodnik|piłkarz|pilkarz", re.I), "zawodnik jagiellonii"),
    (re.compile(r"właściciel|wlasciciel", re.I), "właściciel jagiellonii"),
)


def role_to_tweet_keys(role: str) -> list[str]:
    keys: list[str] = []
    for pattern, key in _ROLE_KEY_MAP:
        if pattern.search(role or ""):
            keys.append(key)
    return keys


def _parse_person(raw: dict[str, Any]) -> Person:
    aliases = tuple(
        str(a).strip() for a in (raw.get("aliases") or []) if str(a).strip()
    )
    neg = tuple(
        str(a).strip() for a in (raw.get("negative_context") or []) if str(a).strip()
    )
    status = str(raw.get("status") or "current").strip().lower()
    if status not in {"current", "former"}:
        status = "current"
    return Person(
        full_name=str(raw.get("full_name") or "").strip(),
        aliases=aliases,
        role=str(raw.get("role") or "").strip(),
        club=str(raw.get("club") or "").strip(),
        status=status,
        ambiguous_surname=bool(raw.get("ambiguous_surname")),
        active_from=(str(raw["active_from"]).strip() if raw.get("active_from") else None),
        negative_context=neg,
    )


@lru_cache(maxsize=1)
def load_people() -> tuple[Person, ...]:
    data = load_yaml(PEOPLE_CONFIG_PATH)
    rows = data.get("people") or []
    people: list[Person] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        person = _parse_person(raw)
        if person.full_name:
            people.append(person)
    return tuple(people)


def clear_people_cache() -> None:
    load_people.cache_clear()


def current_people() -> tuple[Person, ...]:
    return tuple(p for p in load_people() if p.status == "current")


def former_people() -> tuple[Person, ...]:
    return tuple(p for p in load_people() if p.status == "former")


def former_person_labels_folded() -> set[str]:
    """All folded labels of former people (excluded from Jaga term matching)."""
    out: set[str] = set()
    for person in former_people():
        for label in person.all_labels:
            folded = _norm(label)
            if folded:
                out.add(folded)
    return out


def people_jaga_terms() -> set[str]:
    """Folded labels that count as strong people hits (current, non-ambiguous bare + all full names)."""
    out: set[str] = set()
    for person in current_people():
        for label in person.full_name_labels:
            out.add(_norm(label))
        if not person.ambiguous_surname:
            for label in person.bare_labels:
                out.add(_norm(label))
            # Also index folded surname variants from aliases
            for label in person.all_labels:
                out.add(_norm(label))
    return out


def ambiguous_surname_groups() -> tuple[AmbiguousSurnameGroup, ...]:
    """Group current ambiguous people by folded surname."""
    groups: dict[str, dict[str, Any]] = {}
    for person in current_people():
        if not person.ambiguous_surname:
            continue
        key = _norm(person.surname)
        slot = groups.setdefault(
            key,
            {"bare": [], "full": [], "neg": []},
        )
        slot["bare"].extend(person.bare_labels)
        slot["full"].extend(person.full_name_labels)
        slot["neg"].extend(person.negative_context)
    out: list[AmbiguousSurnameGroup] = []
    for slot in groups.values():
        bare = tuple(dict.fromkeys(slot["bare"]))
        full = tuple(dict.fromkeys(slot["full"]))
        neg = tuple(dict.fromkeys(slot["neg"]))
        if bare:
            out.append(AmbiguousSurnameGroup(bare, full, neg))
    return tuple(out)


def strong_jaga_person_entities() -> tuple[str, ...]:
    """Folded entity strings for claim grounding whitelist (current only)."""
    out: list[str] = []
    seen: set[str] = set()
    for person in current_people():
        for label in person.all_labels:
            folded = _fold(label)
            if folded and folded not in seen:
                seen.add(folded)
                out.append(folded)
    return tuple(out)


def decision_makers_prompt_list() -> str:
    """Human-readable list of current decision/ops people for LLM prompts."""
    names: list[str] = []
    for person in current_people():
        role = (person.role or "").lower()
        if any(
            k in role
            for k in ("dyrektor", "trener", "prezes", "działacz", "dzialacz", "zarząd", "zarzad")
        ):
            names.append(person.full_name)
    # Always include ambiguous ops surnames even if role is generic
    if not names:
        names = [p.full_name for p in current_people()[:8]]
    # Prefer unique short display: full_name for multi-word, else surname
    display = []
    seen: set[str] = set()
    for n in names:
        key = _norm(n)
        if key in seen:
            continue
        seen.add(key)
        display.append(n)
    return ", ".join(display) if display else "—"


def tweet_role_whitelist() -> dict[str, list[str]]:
    """Map folded name/alias → allowed tweet role keys (current people only)."""
    mapping: dict[str, list[str]] = {}
    for person in current_people():
        keys = role_to_tweet_keys(person.role)
        if not keys:
            continue
        for label in person.all_labels:
            folded = _fold(label)
            if not folded:
                continue
            mapping.setdefault(folded, [])
            for k in keys:
                if k not in mapping[folded]:
                    mapping[folded].append(k)
    return mapping


def article_anchor_entities() -> tuple[str, ...]:
    """Lowercased tokens that boost quote-cue anchoring in article drafts."""
    base = ["jagiellonia", "jagiellonii", "jaga", "białystok", "bialystok", "widzew"]
    extra: list[str] = []
    for person in list(current_people()) + list(former_people()):
        for label in person.all_labels:
            low = (label or "").lower().strip()
            if len(low) >= 4:
                extra.append(low)
            folded = _fold(label)
            if len(folded) >= 4:
                extra.append(folded)
        for tok in (person.club or "").lower().split():
            if len(tok) >= 4:
                extra.append(tok)
    return tuple(dict.fromkeys([*base, *extra]))


PAST_ROLE_MARKERS = (
    "były",
    "była",
    "byle",
    "byłym",
    "byłego",
    "bylej",
    "wcześniej",
    "wczesniej",
    "dawniej",
    "poprzednio",
    "ex-",
    "ex ",
    "był ",
    "byl ",
    "była ",
    "byla ",
)


def claim_assigns_former_jaga_role(
    claim_text: str,
    quote_text: str,
) -> bool:
    """True when claim ties a former person to a current Jaga role without past framing."""
    folded_claim = _fold(claim_text or "")
    folded_quote = _fold(quote_text or "")
    if "jagiellon" not in folded_claim:
        return False
    role_hit = any(
        r in folded_claim
        for r in ("dyrektor", "trener", "prezes", "zawodnik", "piłkarz", "pilkarz")
    )
    if not role_hit:
        return False
    # Past framing in quote or claim → OK
    surface = f"{folded_claim} {folded_quote}"
    if any(m in surface for m in PAST_ROLE_MARKERS):
        return False
    for person in former_people():
        labels = [_fold(x) for x in person.all_labels if x]
        if any(lab and lab in folded_claim for lab in labels):
            # Role must look like a Jaga club role (not "były…" already filtered)
            if "jagiellon" in folded_claim:
                return True
    return False
