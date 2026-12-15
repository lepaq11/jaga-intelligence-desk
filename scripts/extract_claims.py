#!/usr/bin/env python3
"""Extract editorial claims from jaga-related transcript segments.

Supports dry-run preview, mock responses, and Gemini provider (``--provider gemini``).
Only stdout carries the JSON result. All logs go to stderr / the log file.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any

from ai_config import load_gemini_model
from common import CONFIG_DIR, connect_db, resolve_db_path, setup_logging
from people_config import (
    claim_assigns_former_jaga_role,
    decision_makers_prompt_list,
    strong_jaga_person_entities,
)
from term_disambiguation import (
    fold_polish,
    has_jaga_disambiguation_context,
    segment_has_strong_operational_terms,
)

PROMPT_TEMPLATE_PATH = CONFIG_DIR / "prompts" / "extract_claims.md"

logger = setup_logging("extract_claims")

LLM_NOT_IMPLEMENTED_MSG = (
    "Real LLM provider is not implemented yet. Use --mock, --dry-run, or --provider gemini."
)
GEMINI_API_KEY_MISSING_MSG = (
    "GEMINI_API_KEY is not set. Export it before using --provider gemini."
)

DEFAULT_LIMIT = 5
DEFAULT_MIN_SCORE = 5
GUI_PER_VIDEO_MIN_SCORE = 2
DEFAULT_GEMINI_MODEL = load_gemini_model()
DEFAULT_GEMINI_TEMPERATURE = 0.2
MAX_CLAIMS_PER_SEGMENT = 2
MAX_QUOTE_CHARS = 1200
CLIP_BUFFER_SECONDS = 5

VALID_CLAIM_TYPES = {"fact", "opinion", "rumor", "prediction", "analysis"}
VALID_TONES = {"neutral", "positive", "negative", "sceptical", "alarmist"}
VALID_CONFIDENCE = {"low", "medium", "high"}
VALID_ACTIONS = {"ignore", "monitor", "tweet", "article"}

JAGA_MARKERS = ("jagiellonia", "jagiellonii", "jagiellonią", "jaga", "białystok", "bialystok")
STRONG_JAGA_TERMS = set(JAGA_MARKERS)
DEFAULT_EXCERPT_WINDOW = 500

JAGA_CLUB_IN_CLAIM_MARKERS = (
    "jagiellonia",
    "jagiellonii",
    "jagiellonią",
    "jagiellonie",
    "jagielloniów",
    "jagiellonię",
)

GROUNDING_EVIDENCE_MARKERS = (
    "jagiellonia",
    "jagiellonii",
    "jagiellonią",
    "jagiellonie",
    "jagielloniów",
    "jagiellonię",
    "jaga",
    "białystok",
    "bialystok",
    "białostock",
    "bialostock",
    "białostocki",
    "bialostocki",
)

def _strong_jaga_person_entities() -> tuple[str, ...]:
    return strong_jaga_person_entities()


# Populated from config/people.yaml (current). Kept as a name for older imports/tests.
STRONG_JAGA_PERSON_ENTITIES = _strong_jaga_person_entities()

JAGA_ROLE_PHRASES = (
    "prezes",
    "dyrektor sportowy",
    "dyrektor sportow",
    "pion sportowy",
    "zarząd",
    "zarzad",
    "rada nadzorcza",
)

VALIDATION_WARNINGS = frozenset(
    {
        "ungrounded_jagiellonia_context",
        "ambiguous_club_context",
        "person_role_not_supported_by_quote",
        "weak_quote_context",
        "former_person_jaga_role",
    }
)

DEFAULT_PROMPT_TEMPLATE = """Jesteś asystentem redakcyjnym serwisu JagaUpdates.

Analizujesz fragment automatycznej transkrypcji programu piłkarskiego.

KONTEKST:
- Źródło: {channel_name}
- Tytuł filmu: {video_title}
- URL: {video_url}
- Timestamp: {start_time} - {end_time}
- Dopasowane terminy: {matched_terms}
- Relevance score: {relevance_score}

WAŻNE:
Transkrypcja pochodzi z automatycznych napisów YouTube.
Może zawierać:
- powtórzenia,
- urwane zdania,
- błędy rozpoznawania mowy,
- brak nazwiska mówiącego,
- nieprecyzyjne cytaty.

Twoje zadanie:
Wyciągnij z fragmentu MAKSYMALNIE 2 wartościowe redakcyjnie claims dotyczące Jagiellonii Białystok, jej zawodników, trenerów, dyrektorów, sytuacji organizacyjnej, finansów, transferów (o ile są konkretnie powiązane z Jagiellonią), Ekstraklasy lub kontekstu sportowego.

ZASADY EKSTRAKCJI I REDAKCJI (KRYTYCZNE):
1. TWARDY LIMIT: Maksymalnie 2 claims na fragment. Jeśli 1 claim jest wystarczający lub wyczerpuje fragment, zwróć tylko 1. Jeśli fragment to głównie szum, luźna rozmowa o piłce lub ogólne wypowiedzi bez twardej treści o Jagiellonii, nie twórz żadnych claims (zwróć pustą listę).
2. SĄ TO EDITORIAL LEADS, NIE KAŻDE ZDANIE: Wyciągaj tylko rzeczywiste, istotne z redakcyjnego punktu widzenia doniesienia, decyzje lub wyraźne opinie. Nie dziel tej samej myśli na wiele małych claimów. Unikaj tworzenia wielu claimów o zbliżonym cytacie/kontekście. Preferuj jeden mocniejszy, dobrze osadzony claim nad wieloma słabymi.
3. SZEROKI KONTEKST (NIE WYRYWAJ Z KONTEKSTU): Pole `quote` musi zawierać pełną, spójną, zrozumiałą i bogatą w kontekst wypowiedź z segmentu (zwykle około 30-90 sekund ciągłej mowy, np. 200-900 znaków). Do not output one-sentence quote fragments if the claim depends on broader context. Use the coherent passage from the segment. Popraw czytelność, interpunkcję i oczywiste błędy transkrypcji.
4. UNIKAJ HALUCYNACJI RÓL I KLUBÓW: Nie przypisuj osobom żadnych funkcji ani klubów (np. "dyrektor Jagiellonii"), jeśli nie wynika to bezpośrednio z wypowiedzi lub Whitelist.
5. ROZRÓŻNIAJ CHARAKTER WYPOWIEDZI: W claim i w tweet_draft precyzyjnie rozróżniaj charakter wypowiedzi:
   - potwierdzone fakty (fact),
   - opinie (opinion),
   - spekulacje/plotki (rumor),
   - prognozy (prediction),
   - żarty / ironiczne komentarze / wypowiedzi retoryczne (oznaczaj ostrożnie i wprost w opisie, lub je pomijaj, jeśli nie mają wartości redakcyjnej).

OSOBY DECYZYJNE I OPERACYJNE:
Wzmianki o osobach decyzyjnych Jagiellonii — m.in. {decision_makers} —
mogą być claimem, jeśli dotyczą: struktury klubu, pionu sportowego, transferów, budżetu,
wyboru dyrektora sportowego, odpowiedzialności za okienko transferowe lub skautingu.
Nie pomijaj takich wątków tylko dlatego, że brakuje nazwiska zawodnika na boisku.

Nie wymyślaj faktów.
Nie przypisuj wypowiedzi konkretnej osobie, jeśli segment tego nie potwierdza.
Nie traktuj opinii jako faktu.
Nie wzmacniaj niepewnych informacji — nie podnoś spekulacji do rangi faktów.
Nie cytuj dosłownie fragmentu, jeśli brzmi uszkodzony przez automatyczne napisy.
Jeżeli cytat jest niepewny, ustaw confidence = "low".
Jeśli fragment nie zawiera nic wartościowego, zwróć pustą listę claims.

GROUNDING — ANTYHALUCYNACJE (KRYTYCZNE):
- Nie wolno dopisywać klubu, funkcji, nazwiska, statusu ani relacji, jeśli nie wynika to
  bezpośrednio z cytatu (quote) lub pełnego segmentu.
- Jeśli cytat mówi „prezes tymczasowy”, ale nie mówi jakiego klubu, claim też NIE MOŻE
  dopisać klubu (np. Jagiellonii).
- W razie niepewności ustaw confidence = "low" i action = "ignore" albo nie zwracaj claimu.
- Osoba spoza Jagiellonii (np. Robert Dobrzycki) nie może dostać funkcji w Jagiellonii
  bez bezpośredniego cytatu wskazującego klub.

JĘZYK I STYL:
- Wszystkie pola tekstowe (topic, claim, quote, tweet_draft, article_angle) MUSZĄ być po polsku.
- Nie używaj angielskich nagłówków typu "Transfer Rumor" — pisz po polsku, np. "Plotka transferowa".
- W segmentach z rozmową publicystyczną, gdy brak twardego faktu, stosuj ostrożne formuły w polu claim
  i tweet_draft, np.: "w rozmowie zasugerowano", "padła hipoteza", "rozmówcy spekulowali",
  "według rozmowy w programie".
- Jeśli claim_type to rumor, prediction lub opinion, pola claim i tweet_draft MUSZĄ zawierać
  wyraźny sygnał niepewności (np. "spekulacja", "hipoteza", "możliwe", "według rozmowy").

SKALA importance_score (i spójność z action):
- 1–2 → action: ignore
- 3–4 → action: monitor
- 5–6 → action: tweet
- 7–10 → action: article
Pole action MUSI być spójne z importance_score według powyższej skali.

PRIORYTET PÓL:
- quote (Cytat / oczyszczona wypowiedź) jest ważniejsze niż tweet_draft — służy redakcji jako
  oczyszczony fragment wypowiedzi z programu.
- tweet_draft to pomocniczy szkic tweeta, nie najważniejsze pole.

QUOTE — Cytat / oczyszczona wypowiedź:
Pole quote ma być możliwie wiernym, ale językowo oczyszczonym fragmentem wypowiedzi z transkrypcji:
- popraw interpunkcję, wielkie litery i oczywiste literówki z automatycznych napisów,
- usuń powtórzenia typowe dla napisów YouTube,
- nie zmieniaj sensu,
- nie dopowiadaj faktów,
- nie rób swobodnej parafrazy, jeśli można zachować oryginalną wypowiedź,
- quote może mieć 400–900 znaków, gdy fragment jest wartościowy,
- jeśli fragment jest krótki, quote może być krótsze.

TWEET:
- tweet_draft nie może być clickbaitowy ani alarmistyczny, chyba że wypowiedź w transkrypcji
  rzeczywiście brzmi alarmistycznie — wtedy zachowaj neutralny, redakcyjny ton.

ISTOTNY FRAGMENT WOKÓŁ DOPASOWANYCH TERMINÓW:
{relevant_excerpt}

PEŁNA TRANSKRYPCJA (kontekst):
{text}

Zwróć wyłącznie czysty JSON, bez markdown:

{{
  "claims": [
    {{
      "topic": "",
      "claim": "",
      "claim_type": "fact/opinion/rumor/prediction/analysis",
      "quote": "",
      "entities": [],
      "people": [],
      "clubs": [],
      "tone": "neutral/positive/negative/sceptical/alarmist",
      "confidence": "low/medium/high",
      "importance_score": 1,
      "action": "ignore/monitor/tweet/article",
      "tweet_draft": "",
      "article_angle": ""
    }}
  ]
}}
"""


def load_prompt_template() -> str:
    """Load prompt from config/prompts/extract_claims.md, else embedded default."""
    if PROMPT_TEMPLATE_PATH.exists():
        return PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    return DEFAULT_PROMPT_TEMPLATE


def connect_readonly():
    """Open a read-only SQLite connection (dry-run must not write)."""
    db_path = resolve_db_path()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def validate_run_mode(args: argparse.Namespace) -> None:
    """Ensure we have a supported execution mode before touching segment state."""
    if args.dry_run:
        return
    if args.provider == "mock":
        return
    if args.provider == "gemini":
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError(GEMINI_API_KEY_MISSING_MSG)
        return
    raise RuntimeError(LLM_NOT_IMPLEMENTED_MSG)


def resolve_provider(args: argparse.Namespace) -> None:
    """Normalize --mock / --dry-run / --provider into args.provider."""
    if args.mock:
        if args.provider and args.provider != "mock":
            raise RuntimeError("Use either --mock or --provider, not both with conflicting values.")
        args.provider = "mock"
    elif args.dry_run:
        args.provider = "dry-run"
    elif args.provider is None:
        args.provider = None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extract editorial claims from segments.")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument(
        "--min-score",
        type=int,
        default=DEFAULT_MIN_SCORE,
        help=(
            "Minimum relevance_score (default: 5). GUI per-video uses "
            f"{GUI_PER_VIDEO_MIN_SCORE}; batch default stays {DEFAULT_MIN_SCORE}."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Select segments and build prompts, but write nothing to the DB.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Alias for --provider mock (test response, writes to DB).",
    )
    parser.add_argument(
        "--provider",
        choices=("mock", "gemini"),
        default=None,
        help="LLM provider: mock (test) or gemini (real API).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_GEMINI_MODEL,
        help=f"Gemini model name (default: {DEFAULT_GEMINI_MODEL}).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=DEFAULT_GEMINI_TEMPERATURE,
        help=f"Gemini sampling temperature (default: {DEFAULT_GEMINI_TEMPERATURE}).",
    )
    parser.add_argument(
        "--preview-prompts",
        type=int,
        default=0,
        help="Print N built prompts to stderr (stdout stays clean JSON).",
    )
    parser.add_argument(
        "--video-id",
        type=str,
        default=None,
        help="Process segments only for this video_id (optional).",
    )
    parser.add_argument(
        "--segment-id",
        type=int,
        default=None,
        help="Process exactly this segment_id (ignores --video-id, --limit, --min-score).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-extract when claims_status is processed/no_claims (with --segment-id).",
    )
    args = parser.parse_args(argv)
    resolve_provider(args)
    return args


def get_segment_by_id(conn, segment_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT
          s.segment_id,
          s.video_id,
          s.start_time,
          s.end_time,
          s.start_seconds,
          s.end_seconds,
          s.text,
          s.relevance_score,
          s.matched_terms,
          s.claims_status,
          s.segment_source,
          s.manual_timestamp,
          v.channel_name,
          v.title AS video_title,
          v.url AS video_url
        FROM transcript_segments s
        JOIN videos v ON v.video_id = s.video_id
        WHERE s.segment_id = ?
        """,
        (segment_id,),
    ).fetchone()
    return dict(row) if row else None


def resolve_segment_for_extraction(
    conn,
    segment_id: int,
    *,
    force: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    segment = get_segment_by_id(conn, segment_id)
    if not segment:
        return None, f"Segment not found: {segment_id}"
    text = (segment.get("text") or "").strip()
    if not text:
        return segment, "no_claims"
    status = segment.get("claims_status") or "pending"
    allowed = {"pending", "claim_error"}
    if force:
        allowed.update({"processed", "no_claims"})
    if status not in allowed:
        return (
            None,
            f"Segment {segment_id} has claims_status={status!r}; use --force to re-extract.",
        )
    return segment, None


def get_candidate_segments(
    conn,
    min_score: int,
    limit: int,
    video_id: str | None = None,
) -> list[dict[str, Any]]:
    """Select pending jaga-related segments with relevance_score >= min_score."""
    sql = """
        SELECT
          s.segment_id,
          s.video_id,
          s.start_time,
          s.end_time,
          s.start_seconds,
          s.end_seconds,
          s.text,
          s.relevance_score,
          s.matched_terms,
          v.channel_name,
          v.title AS video_title,
          v.url AS video_url
        FROM transcript_segments s
        JOIN videos v ON v.video_id = s.video_id
        WHERE s.is_jaga_related = 1
          AND s.relevance_score >= ?
          AND COALESCE(s.claims_status, 'pending') IN ('pending', 'claim_error')
    """
    params: list[Any] = [min_score]
    if video_id:
        sql += " AND s.video_id = ?"
        params.append(video_id)
    sql += """
        ORDER BY s.relevance_score DESC, s.start_seconds ASC
        LIMIT ?
    """
    params.append(limit)
    cur = conn.execute(sql, params)
    return [dict(row) for row in cur.fetchall()]


def count_pending_jaga_segments(
    conn,
    *,
    min_score: int,
    video_id: str | None = None,
) -> dict[str, int]:
    """Count pending jaga segments total and those meeting min_score (batch filter)."""
    base_sql = """
        SELECT COUNT(*) FROM transcript_segments s
        WHERE s.is_jaga_related = 1
          AND COALESCE(s.claims_status, 'pending') IN ('pending', 'claim_error')
    """
    params: list[Any] = []
    if video_id:
        base_sql += " AND s.video_id = ?"
        params.append(video_id)
    total = int(conn.execute(base_sql, params).fetchone()[0])
    above_sql = base_sql + " AND s.relevance_score >= ?"
    above_params = [*params, min_score]
    above = int(conn.execute(above_sql, above_params).fetchone()[0])
    return {"total_pending": total, "above_min_score": above}


def video_id_filter_value(args: argparse.Namespace) -> str | None:
    raw = getattr(args, "video_id", None)
    if not raw:
        return None
    stripped = str(raw).strip()
    return stripped or None


def parse_matched_terms(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(t).strip() for t in raw if str(t).strip()]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(t).strip() for t in parsed if str(t).strip()]
        if isinstance(parsed, dict):
            all_terms = []
            if "strong" in parsed:
                all_terms.extend(parsed["strong"])
            if "weak" in parsed:
                all_terms.extend(parsed["weak"])
            return [str(t).strip() for t in all_terms if str(t).strip()]
    except (json.JSONDecodeError, TypeError):
        pass
    return [t.strip() for t in str(raw).split(",") if t.strip()]


NO_CLAIMS_OPERATIONAL_NOTE = "Segment selected but model returned no claims."


def normalize_term(term: str) -> str:
    return term.strip().lower()


def has_strong_jaga_term(matched_terms: list[str]) -> bool:
    """True when matched terms include Jagiellonia/Jaga/Białystok (not only surnames)."""
    for term in matched_terms:
        key = normalize_term(term)
        if key in STRONG_JAGA_TERMS:
            return True
        if any(marker in key for marker in STRONG_JAGA_TERMS):
            return True
    return False


def find_first_term_position(text: str, matched_terms: list[str]) -> int | None:
    """Return char index of the earliest matched term in *text*, or None."""
    first_pos: int | None = None
    for term in matched_terms:
        if not term.strip():
            continue
        match = re.search(re.escape(term), text, flags=re.IGNORECASE)
        if match:
            pos = match.start()
            if first_pos is None or pos < first_pos:
                first_pos = pos
    return first_pos


def extract_relevant_excerpt(
    segment_text: str,
    matched_terms: list[str],
    window_chars: int = DEFAULT_EXCERPT_WINDOW,
) -> str:
    """Return ~window_chars of text centered on the first matched term."""
    text = (segment_text or "").strip()
    if not text:
        return ""

    first_pos = find_first_term_position(text, matched_terms) if matched_terms else None
    if first_pos is None:
        return text[:window_chars].strip()

    half = max(1, window_chars // 2)
    start = max(0, first_pos - half)
    end = min(len(text), start + window_chars)
    if end - start < window_chars:
        start = max(0, end - window_chars)

    excerpt = text[start:end].strip()
    if start > 0:
        excerpt = "..." + excerpt
    if end < len(text):
        excerpt = excerpt + "..."
    return excerpt


def focus_text_on_terms(
    text: str,
    matched_terms: list[str],
    max_chars: int,
) -> str:
    """Return up to *max_chars* starting at the first matched term."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""

    pos = find_first_term_position(cleaned, matched_terms)
    if pos is None:
        return cleaned[:max_chars].strip()

    snippet = cleaned[pos:]
    if snippet.startswith("..."):
        snippet = snippet[3:].lstrip()
    return snippet[:max_chars].strip()


def build_claims_prompt(segment: dict[str, Any]) -> str:
    matched_terms = parse_matched_terms(segment.get("matched_terms"))
    text = segment.get("text") or ""
    relevant_excerpt = extract_relevant_excerpt(text, matched_terms)
    return load_prompt_template().format(
        channel_name=segment.get("channel_name") or "",
        video_title=segment.get("video_title") or "",
        video_url=segment.get("video_url") or "",
        start_time=segment.get("start_time") or "",
        end_time=segment.get("end_time") or "",
        matched_terms=", ".join(matched_terms) if matched_terms else "",
        relevance_score=segment.get("relevance_score") or 0,
        relevant_excerpt=relevant_excerpt,
        text=text,
        decision_makers=decision_makers_prompt_list(),
    )


def seconds_to_hhmmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def resolve_clip_command(segment: dict[str, Any]) -> str:
    """Build yt-dlp clip command when segment has URL and time bounds."""
    video_url = (segment.get("video_url") or "").strip()
    video_id = (segment.get("video_id") or "").strip()
    start = segment.get("start_seconds")
    end = segment.get("end_seconds")
    if not video_url or not video_id or start is None or end is None:
        return ""
    try:
        start_f = float(start)
        end_f = float(end)
    except (TypeError, ValueError):
        return ""
    return build_clip_command(video_url, start_f, end_f, video_id)


def build_clip_command(
    video_url: str,
    start_seconds: float,
    end_seconds: float,
    video_id: str,
    claim_id: int | None = None,
) -> str:
    start = seconds_to_hhmmss(float(start_seconds) - CLIP_BUFFER_SECONDS)
    end = seconds_to_hhmmss(float(end_seconds) + CLIP_BUFFER_SECONDS)
    output = f"clips/{video_id}_{start.replace(':', '')}.%(ext)s"
    return (
        f'yt-dlp --download-sections "*{start}-{end}" --force-keyframes-at-cuts '
        f'-f "bv*[height<=480]+ba/b[height<=480]" --merge-output-format mp4 '
        f'-o "{output}" "{video_url}"'
    )


def generate_mock_response(segment: dict[str, Any]) -> str:
    """Produce a simple example LLM JSON response from the segment."""
    text = (segment.get("text") or "").strip()
    relevance = int(segment.get("relevance_score") or 0)
    matched_terms = parse_matched_terms(segment.get("matched_terms"))
    excerpt = extract_relevant_excerpt(text, matched_terms)

    claim_text = focus_text_on_terms(text, matched_terms, 300)
    quote = focus_text_on_terms(text, matched_terms, 700)
    tweet_draft = focus_text_on_terms(text, matched_terms, 240)

    clubs: list[str] = []
    if has_strong_jaga_term(matched_terms) or any(marker in excerpt.lower() for marker in JAGA_MARKERS):
        clubs.append("Jagiellonia Białystok")

    if not has_strong_jaga_term(matched_terms):
        action = "monitor"
        importance = min(3, relevance + 1)
    elif relevance >= 7:
        action = "article"
        importance = min(10, relevance + 1)
    elif relevance >= 5:
        action = "tweet"
        importance = min(10, relevance + 1)
    else:
        action = "monitor"
        importance = min(10, relevance + 1)

    claim = {
        "topic": "Jagiellonia - wzmianka w segmencie",
        "claim": claim_text,
        "claim_type": "analysis",
        "quote": quote,
        "entities": matched_terms,
        "people": [],
        "clubs": clubs,
        "tone": "neutral",
        "confidence": "low",
        "importance_score": importance,
        "action": action,
        "tweet_draft": tweet_draft,
        "article_angle": f"Kontekst: {segment.get('video_title') or ''}".strip(),
    }
    return json.dumps({"claims": [claim]}, ensure_ascii=False)


def get_model_response_gemini(prompt: str, model: str, temperature: float) -> str:
    """Call Gemini and return raw JSON text from the model response."""
    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError(GEMINI_API_KEY_MISSING_MSG)

    from google import genai
    from google.genai import types

    client = genai.Client()
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=temperature,
            response_mime_type="application/json",
        ),
    )

    text = getattr(response, "text", None)
    if not text:
        raise ValueError("Empty response from Gemini")
    return text


def get_model_response(segment: dict[str, Any], opts: argparse.Namespace) -> tuple[str, str]:
    """Return (raw_response, source_model) for a segment."""
    if opts.provider == "mock":
        return generate_mock_response(segment), "mock"

    if opts.provider == "gemini":
        prompt = build_claims_prompt(segment)
        raw = get_model_response_gemini(prompt, opts.model, opts.temperature)
        return raw, opts.model

    raise RuntimeError(LLM_NOT_IMPLEMENTED_MSG)


def parse_model_response(text: str) -> dict[str, Any]:
    """Parse and validate the raw model response into a dict with 'claims'."""
    if text is None:
        raise ValueError("Empty model response")

    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    cleaned = cleaned.strip()

    if not cleaned:
        raise ValueError("Empty model response after cleanup")

    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Model response is not a JSON object")
    if "claims" not in data:
        raise ValueError("Model response missing 'claims' key")
    if not isinstance(data["claims"], list):
        raise ValueError("'claims' is not a list")
    return data


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(value)]


def _clamp_choice(value: Any, allowed: set[str], default: str) -> str:
    if isinstance(value, str) and value.strip().lower() in allowed:
        return value.strip().lower()
    return default


def _coerce_importance(value: Any) -> int:
    try:
        score = int(round(float(value)))
    except (TypeError, ValueError):
        score = 1
    return max(1, min(10, score))


def _claim_surface_text(claim: dict[str, Any]) -> str:
    parts = [
        claim.get("claim") or "",
        claim.get("topic") or "",
        claim.get("quote") or "",
        claim.get("tweet_draft") or "",
        claim.get("article_angle") or "",
    ]
    clubs_raw = claim.get("clubs")
    if isinstance(clubs_raw, list):
        parts.extend(str(c) for c in clubs_raw)
    elif clubs_raw:
        parts.append(str(clubs_raw))
    return "\n".join(parts)


def _text_has_any_marker(text: str, markers: tuple[str, ...]) -> bool:
    folded = fold_polish(text or "")
    return any(marker in folded for marker in markers)


def claim_mentions_jaga_club(claim: dict[str, Any]) -> bool:
    return _text_has_any_marker(_claim_surface_text(claim), JAGA_CLUB_IN_CLAIM_MARKERS)


def evidence_supports_jaga(*, quote: str, segment_text: str) -> bool:
    return _text_has_any_marker(f"{quote}\n{segment_text}", GROUNDING_EVIDENCE_MARKERS)


def claim_has_strong_jaga_entity(claim: dict[str, Any]) -> bool:
    return _text_has_any_marker(_claim_surface_text(claim), _strong_jaga_person_entities())


def is_known_jaga_person(name: str) -> bool:
    folded = fold_polish(name or "")
    if not folded:
        return False
    return any(
        entity in folded or folded in entity for entity in _strong_jaga_person_entities()
    )


def _people_from_claim(claim: dict[str, Any]) -> list[str]:
    people = _coerce_str_list(claim.get("people"))
    for entity in _coerce_str_list(claim.get("entities")):
        if entity not in people:
            people.append(entity)
    return people


def qualifies_jaga_entity_exception(
    claim: dict[str, Any],
    *,
    segment_text: str,
    matched_terms: list[str] | None = None,
) -> bool:
    if not claim_has_strong_jaga_entity(claim):
        return False
    context_text = f"{segment_text} {' '.join(matched_terms or [])}"
    if not has_jaga_disambiguation_context(context_text):
        return False
    return segment_has_strong_operational_terms(
        {"text": segment_text, "matched_terms": matched_terms or []}
    )


def validate_claim_grounding(
    claim: dict[str, Any],
    *,
    segment_text: str,
    matched_terms: list[str] | None = None,
) -> str | None:
    """Return validation_warning code or None if claim is grounded."""
    quote = claim.get("quote") or ""
    segment = segment_text or ""
    claim_text = claim.get("claim") or ""

    if len(quote.strip()) < 50 or len(quote.strip().split()) < 10:
        return "weak_quote_context"

    if claim_assigns_former_jaga_role(claim_text, quote):
        return "former_person_jaga_role"

    if claim_mentions_jaga_club(claim):
        if evidence_supports_jaga(quote=quote, segment_text=segment):
            # Still flag former-person role hallucinations even when quote mentions Jaga.
            return None
        if qualifies_jaga_entity_exception(
            claim, segment_text=segment, matched_terms=matched_terms
        ):
            return None
        return "ungrounded_jagiellonia_context"

    folded_claim = fold_polish(claim_text)
    folded_quote = fold_polish(quote)
    role_in_claim = any(role in folded_claim for role in JAGA_ROLE_PHRASES)
    role_in_quote = any(role in folded_quote for role in JAGA_ROLE_PHRASES)

    if role_in_claim and role_in_quote and not evidence_supports_jaga(
        quote=quote, segment_text=segment
    ):
        for person in _people_from_claim(claim):
            if person and not is_known_jaga_person(person):
                return "person_role_not_supported_by_quote"
        if "jagiellon" in folded_claim:
            return "ungrounded_jagiellonia_context"

    clubs = _coerce_str_list(claim.get("clubs"))
    if clubs and not evidence_supports_jaga(quote=quote, segment_text=segment):
        if any("jagiellon" in fold_polish(c) for c in clubs):
            return "ungrounded_jagiellonia_context"

    return None


def claim_tokens(claim_text: str) -> set[str]:
    text = fold_polish(claim_text.lower())
    text = re.sub(r"[^\w\s]", "", text)
    return set(text.split())


def are_claims_similar(c1: dict[str, Any], c2: dict[str, Any]) -> bool:
    tokens1 = claim_tokens(c1.get("claim") or "")
    tokens2 = claim_tokens(c2.get("claim") or "")
    if tokens1 and tokens2:
        jaccard = len(tokens1 & tokens2) / len(tokens1 | tokens2)
        if jaccard > 0.6:
            return True
            
    q1 = (c1.get("quote") or "").strip().lower()
    q2 = (c2.get("quote") or "").strip().lower()
    if q1 and q2:
        if q1 in q2 or q2 in q1:
            return True
        q_tok1 = claim_tokens(q1)
        q_tok2 = claim_tokens(q2)
        if q_tok1 and q_tok2:
            q_jaccard = len(q_tok1 & q_tok2) / len(q_tok1 | q_tok2)
            if q_jaccard > 0.7:
                return True
    return False


def deduplicate_claims(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not claims:
        return []
    def claim_priority_key(c: dict[str, Any]) -> float:
        importance = int(c.get("importance_score") or 1)
        conf = c.get("confidence") or "low"
        conf_score = 3 if conf == "high" else (2 if conf == "medium" else 1)
        has_warning = 0 if c.get("validation_warning") else 1
        return has_warning * 1000 + importance * 10 + conf_score

    sorted_claims = sorted(claims, key=claim_priority_key, reverse=True)
    unique_claims: list[dict[str, Any]] = []
    for c in sorted_claims:
        is_dup = False
        for kept in unique_claims:
            if are_claims_similar(c, kept):
                is_dup = True
                break
        if not is_dup:
            unique_claims.append(c)
    return unique_claims[:2]


def apply_grounding_validation(
    claim: dict[str, Any],
    *,
    segment_text: str,
    matched_terms: list[str] | None = None,
) -> dict[str, Any]:
    warning = validate_claim_grounding(
        claim, segment_text=segment_text, matched_terms=matched_terms
    )
    if not warning:
        return claim
    updated = dict(claim)
    updated["validation_warning"] = warning
    updated["confidence"] = "low"
    updated["action"] = "ignore"
    updated["status"] = "needs_verification"
    return updated


def normalize_claim(raw_claim: dict[str, Any]) -> dict[str, Any]:
    """Normalize one raw claim dict into a DB-ready record."""
    claim_type = _clamp_choice(raw_claim.get("claim_type"), VALID_CLAIM_TYPES, "analysis")
    action = _clamp_choice(raw_claim.get("action"), VALID_ACTIONS, "monitor")
    importance = _coerce_importance(raw_claim.get("importance_score"))

    # Demote article when score is too low (before enforcing article minimum).
    if action == "article" and importance <= 4:
        action = "monitor"

    if action == "article":
        importance = max(importance, 7)
    elif action == "tweet":
        importance = max(importance, 5)

    topic = (raw_claim.get("topic") or "").strip() or None
    # TODO: add language validator for topic/claim/tweet_draft (e.g. flag English headings);
    # English possessives like "Smith's" may pass through for now.

    quote = (raw_claim.get("quote") or "").strip() or None
    if quote and len(quote) > MAX_QUOTE_CHARS:
        quote = quote[: MAX_QUOTE_CHARS - 3].rstrip() + "..."

    return {
        "topic": topic,
        "claim": (raw_claim.get("claim") or "").strip(),
        "claim_type": claim_type,
        "quote": quote,
        "entities": json.dumps(_coerce_str_list(raw_claim.get("entities")), ensure_ascii=False),
        "people": json.dumps(_coerce_str_list(raw_claim.get("people")), ensure_ascii=False),
        "clubs": json.dumps(_coerce_str_list(raw_claim.get("clubs")), ensure_ascii=False),
        "tone": _clamp_choice(raw_claim.get("tone"), VALID_TONES, "neutral"),
        "confidence": _clamp_choice(raw_claim.get("confidence"), VALID_CONFIDENCE, "low"),
        "importance_score": importance,
        "action": action,
        "tweet_draft": (raw_claim.get("tweet_draft") or "").strip() or None,
        "article_angle": (raw_claim.get("article_angle") or "").strip() or None,
    }


def delete_existing_claims(conn, segment_id: int) -> None:
    conn.execute("DELETE FROM transcript_claims WHERE segment_id = ?", (segment_id,))


def update_segment_claims_status(conn, segment_id: int, status: str) -> None:
    conn.execute(
        "UPDATE transcript_segments SET claims_status = ? WHERE segment_id = ?",
        (status, segment_id),
    )


def insert_claims(
    conn,
    segment: dict[str, Any],
    claims: list[dict[str, Any]],
    source_model: str,
) -> int:
    created_at = datetime.now(timezone.utc).isoformat()
    inserted = 0
    for claim in claims:
        if not claim["claim"]:
            continue

        clip_command = resolve_clip_command(segment)

        conn.execute(
            """
            INSERT INTO transcript_claims (
                segment_id, video_id, channel_name, video_title, video_url,
                start_time, end_time, start_seconds, end_seconds,
                topic, claim, claim_type, quote,
                entities, people, clubs,
                tone, confidence, importance_score, action,
                tweet_draft, article_angle, clip_command,
                source_model, status, validation_warning, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                segment["segment_id"],
                segment["video_id"],
                segment.get("channel_name"),
                segment.get("video_title"),
                segment.get("video_url"),
                segment.get("start_time"),
                segment.get("end_time"),
                segment.get("start_seconds"),
                segment.get("end_seconds"),
                claim["topic"],
                claim["claim"],
                claim["claim_type"],
                claim["quote"],
                claim["entities"],
                claim["people"],
                claim["clubs"],
                claim["tone"],
                claim["confidence"],
                claim["importance_score"],
                claim["action"],
                claim["tweet_draft"],
                claim["article_angle"],
                clip_command,
                source_model,
                claim.get("status", "new"),
                claim.get("validation_warning"),
                created_at,
            ),
        )
        inserted += 1
    return inserted


def process_segment(
    conn,
    segment: dict[str, Any],
    opts: argparse.Namespace,
) -> dict[str, Any]:
    segment_id = segment["segment_id"]
    claims_status = "claim_error"
    claims_created = 0

    try:
        raw_response, source_model = get_model_response(segment, opts)
        parsed = parse_model_response(raw_response)
        raw_claims = parsed.get("claims") or []
        matched_terms = parse_matched_terms(segment.get("matched_terms"))
        segment_text = segment.get("text") or ""
        normalized: list[dict[str, Any]] = []
        for raw in raw_claims:
            if not isinstance(raw, dict):
                continue
            item = normalize_claim(raw)
            if not item["claim"]:
                continue
            item = apply_grounding_validation(
                item,
                segment_text=segment_text,
                matched_terms=matched_terms,
            )
            normalized.append(item)

        deduplicated = deduplicate_claims(normalized)

        delete_existing_claims(conn, segment_id)
        if deduplicated:
            claims_created = insert_claims(conn, segment, deduplicated, source_model)
            claims_status = "processed" if claims_created else "no_claims"
        else:
            claims_status = "no_claims"

        update_segment_claims_status(conn, segment_id, claims_status)
        conn.commit()
        logger.info(
            "Segment %s -> %s (%d claim(s))", segment_id, claims_status, claims_created
        )
    except Exception as exc:  # noqa: BLE001 - keep processing other segments
        logger.error("Claim extraction failed for segment %s: %s", segment_id, exc)
        claims_status = "claim_error"
        try:
            update_segment_claims_status(conn, segment_id, "claim_error")
            conn.commit()
        except Exception as db_exc:  # noqa: BLE001
            logger.exception("DB update failed for segment %s: %s", segment_id, db_exc)
            conn.rollback()

    return {
        "segment_id": segment_id,
        "video_id": segment.get("video_id"),
        "start_time": segment.get("start_time"),
        "end_time": segment.get("end_time"),
        "claims_created": claims_created,
        "claims_status": claims_status,
    }


def _append_no_claims_note(result: dict[str, Any], segment: dict[str, Any]) -> dict[str, Any]:
    if result.get("claims_status") == "no_claims" and segment_has_strong_operational_terms(segment):
        result["no_claims_note"] = NO_CLAIMS_OPERATIONAL_NOTE
    return result


def process_segment_dry_run(segment: dict[str, Any]) -> dict[str, Any]:
    return {
        "segment_id": segment["segment_id"],
        "video_id": segment.get("video_id"),
        "start_time": segment.get("start_time"),
        "end_time": segment.get("end_time"),
        "claims_created": 0,
        "claims_status": "dry_run",
    }


def print_prompt_previews(segments: list[dict[str, Any]], count: int) -> None:
    if count <= 0 or not segments:
        return
    print("\n--- prompt preview (stderr) ---", file=sys.stderr)
    for idx, segment in enumerate(segments[:count], start=1):
        prompt = build_claims_prompt(segment)
        print(
            f"[{idx}] segment_id={segment['segment_id']} video={segment.get('video_id')}\n"
            f"{prompt}\n--- end prompt {idx} ---\n",
            file=sys.stderr,
        )


def build_summary(
    results: list[dict[str, Any]],
    args: argparse.Namespace,
    *,
    jaga_stats: dict[str, int] | None = None,
    jaga_below_min_score_warning: str | None = None,
) -> dict[str, Any]:
    video_filter = video_id_filter_value(args)
    summary: dict[str, Any] = {
        "checked_segments_count": len(results),
        "processed_segments_count": sum(r["claims_status"] == "processed" for r in results),
        "no_claims_segments_count": sum(r["claims_status"] == "no_claims" for r in results),
        "claim_error_count": sum(r["claims_status"] == "claim_error" for r in results),
        "claims_created_count": sum(r["claims_created"] for r in results),
        "video_id_filter": video_filter,
        "segment_id_filter": getattr(args, "segment_id", None),
        "min_score": args.min_score,
        "min_score_applied": None if (video_filter or args.segment_id) else args.min_score,
        "results": results,
    }
    if jaga_stats:
        summary["pending_jaga_segments_total"] = jaga_stats.get("total_pending", 0)
        summary["pending_jaga_segments_above_min_score"] = jaga_stats.get(
            "above_min_score", 0
        )
    if jaga_below_min_score_warning:
        summary["jaga_below_min_score_warning"] = jaga_below_min_score_warning
    if args.dry_run:
        summary["provider"] = "dry-run"
    elif args.provider:
        summary["provider"] = args.provider
        if args.provider == "gemini":
            summary["model"] = args.model
    return summary


def error_payload(args: argparse.Namespace, message: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "checked_segments_count": 0,
        "processed_segments_count": 0,
        "no_claims_segments_count": 0,
        "claim_error_count": 0,
        "claims_created_count": 0,
        "video_id_filter": video_id_filter_value(args),
        "results": [],
        "error": message,
    }
    if args.provider == "gemini":
        payload["provider"] = "gemini"
        payload["model"] = args.model
    return payload


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        validate_run_mode(args)

        if args.dry_run:
            conn = connect_readonly()
        else:
            conn = connect_db()

        try:
            jaga_stats: dict[str, int] | None = None
            jaga_warning: str | None = None
            segments: list[dict[str, Any]] = []

            if args.segment_id is not None:
                segment, resolve_error = resolve_segment_for_extraction(
                    conn, args.segment_id, force=bool(args.force)
                )
                if resolve_error == "no_claims":
                    results = [
                        {
                            "segment_id": args.segment_id,
                            "video_id": (segment or {}).get("video_id"),
                            "claims_created": 0,
                            "claims_status": "no_claims",
                        }
                    ]
                    summary = build_summary(results, args)
                    print(json.dumps(summary, ensure_ascii=False, indent=2))
                    return 0
                if resolve_error or segment is None:
                    print(json.dumps(error_payload(args, resolve_error or "unknown"), ensure_ascii=False, indent=2))
                    return 1
                segments = [segment]
                logger.info(
                    "Selected segment_id=%s (single-segment mode, force=%s)",
                    args.segment_id,
                    bool(args.force),
                )
            else:
                video_filter = video_id_filter_value(args)
                jaga_stats = count_pending_jaga_segments(
                    conn, min_score=args.min_score, video_id=video_filter
                )
                segments = get_candidate_segments(
                    conn, args.min_score, args.limit, video_id=video_filter
                )
                if (
                    not segments
                    and not video_filter
                    and jaga_stats["total_pending"] > 0
                    and jaga_stats["above_min_score"] == 0
                ):
                    jaga_warning = "Jaga segments found, but below extraction min_score."
                if video_filter:
                    logger.info(
                        "Selected %d candidate segment(s) for video_id=%s "
                        "(per-video: all pending jaga-related, limit=%d)",
                        len(segments),
                        video_filter,
                        args.limit,
                    )
                else:
                    logger.info(
                        "Selected %d candidate segment(s) (min_score=%d, limit=%d)",
                        len(segments),
                        args.min_score,
                        args.limit,
                    )
                if jaga_warning:
                    logger.warning(jaga_warning)

            print_prompt_previews(segments, int(args.preview_prompts))

            if args.dry_run:
                logger.info("Dry-run mode: read-only DB, no writes")
                results = [process_segment_dry_run(s) for s in segments]
            else:
                results = [process_segment(conn, s, args) for s in segments]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - top-level guard for a CLI script
        logger.error("Claim extraction failed: %s", exc)
        print(json.dumps(error_payload(args, str(exc)), ensure_ascii=False, indent=2))
        return 1

    summary = build_summary(
        results,
        args,
        jaga_stats=jaga_stats,
        jaga_below_min_score_warning=jaga_warning,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    logger.info(
        "Done: %d checked, %d processed, %d no_claims, %d errors, %d claims",
        summary["checked_segments_count"],
        summary["processed_segments_count"],
        summary["no_claims_segments_count"],
        summary["claim_error_count"],
        summary["claims_created_count"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
