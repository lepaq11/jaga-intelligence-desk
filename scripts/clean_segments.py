#!/usr/bin/env python3
"""Clean transcript segments with Gemini (punctuation, ASR fixes) + key sentences."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from ai_config import load_gemini_model  # noqa: E402
from common import CONFIG_DIR, connect_db, setup_logging  # noqa: E402
from people_config import current_people, former_people, load_people  # noqa: E402
from segment_transcript import (  # noqa: E402
    remove_adjacent_duplicate_ngrams,
    remove_adjacent_duplicate_words,
)
from term_disambiguation import (  # noqa: E402
    STRONG_JAGA_TERMS,
    fold_polish,
    term_in_text,
)

logger = setup_logging("clean_segments")

PROMPT_PATH = CONFIG_DIR / "prompts" / "clean_segment.md"
CLEANUP_CONFIG_PATH = CONFIG_DIR / "cleanup.yaml"
DEFAULT_PROMPT_VERSION = "2"

MIN_LENGTH_RATIO = 0.60
MAX_LENGTH_RATIO = 1.30


class GeminiAPIError(Exception):
    """Normalized Gemini / provider failure for cleanup retries."""

    def __init__(
        self,
        reason: str,
        *,
        retryable: bool = False,
        daily_quota: bool = False,
        model_not_found: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.daily_quota = daily_quota
        self.model_not_found = model_not_found
        self.retry_after = retry_after


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_cleanup_config(path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or CLEANUP_CONFIG_PATH
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        with cfg_path.open(encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if isinstance(loaded, dict):
            raw = loaded
    model = str(raw.get("model") or "").strip() or load_gemini_model()
    return {
        "enabled": bool(raw.get("enabled", True)),
        "min_mentions": int(raw.get("min_mentions", 2) or 2),
        "model": model,
        "temperature": float(raw.get("temperature", 0.2) or 0.2),
        "max_segments_per_stream": int(raw.get("max_segments_per_stream", 40) or 40),
        "prompt_version": str(raw.get("prompt_version") or DEFAULT_PROMPT_VERSION).strip()
        or DEFAULT_PROMPT_VERSION,
        "requests_per_minute": float(raw.get("requests_per_minute", 8) or 8),
        "max_retries": int(raw.get("max_retries", 3) or 3),
    }


def load_prompt_template() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def qualification_terms() -> list[str]:
    """Unique terms for mention counting (watch_terms + current people only)."""
    from segment_transcript import load_watch_terms

    seen: set[str] = set()
    out: list[str] = []
    watch, _stems = load_watch_terms()
    for term in watch:
        t = str(term or "").strip()
        if len(t) < 2:
            continue
        key = fold_polish(t)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    for person in current_people():
        for label in person.all_labels:
            t = str(label or "").strip()
            if len(t) < 2:
                continue
            key = fold_polish(t)
            if key in seen:
                continue
            seen.add(key)
            out.append(t)
    return out


def count_keyword_mentions(text: str, terms: list[str] | None = None) -> int:
    """Count non-overlapping keyword hits (longest match wins)."""
    terms = terms if terms is not None else qualification_terms()
    norm_text = fold_polish(text or "")
    spans: list[tuple[int, int, int]] = []
    for term in terms:
        norm_term = fold_polish(term.strip())
        if len(norm_term) < 2:
            continue
        pattern = r"(?<!\w)" + re.escape(norm_term) + r"(?!\w)"
        for m in re.finditer(pattern, norm_text):
            spans.append((m.end() - m.start(), m.start(), m.end()))
    if not spans:
        return 0
    spans.sort(key=lambda s: (-s[0], s[1]))
    taken: list[tuple[int, int]] = []
    total = 0
    for _length, start, end in spans:
        if any(not (end <= a or start >= b) for a, b in taken):
            continue
        taken.append((start, end))
        total += 1
    return total


def segment_qualifies(text: str, min_mentions: int = 2, terms: list[str] | None = None) -> bool:
    return count_keyword_mentions(text, terms=terms) >= int(min_mentions)


def select_cleanup_candidates(
    rows: list[Any],
    *,
    min_mentions: int,
    max_segments: int,
    terms: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Pick jaga-related segments to clean (top mentions, process in time order)."""
    terms = terms if terms is not None else qualification_terms()
    qualified: list[dict[str, Any]] = []
    for row in rows:
        if hasattr(row, "keys"):
            sid = int(row["segment_id"])
            text = row["text"] or ""
            is_jaga = int(row["is_jaga_related"] or 0)
            relevance = int(row["relevance_score"] or 0)
            start_seconds = float(row["start_seconds"] or 0)
        else:
            sid = int(row[0])
            text = row[1] or ""
            is_jaga = int(row[2] or 0)
            relevance = int(row[3] or 0)
            start_seconds = float(row[4] or 0)
        if is_jaga != 1:
            continue
        mentions = count_keyword_mentions(text, terms=terms)
        if mentions < int(min_mentions):
            continue
        qualified.append(
            {
                "segment_id": sid,
                "text": text,
                "mentions": mentions,
                "relevance_score": relevance,
                "start_seconds": start_seconds,
            }
        )
    qualified.sort(
        key=lambda c: (-c["mentions"], -c["relevance_score"], c["start_seconds"])
    )
    capped = qualified[: max(0, int(max_segments))]
    capped.sort(key=lambda c: c["start_seconds"])
    return capped


def input_hash_for_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def dedupe_rolling_captions(text: str) -> str:
    """Deterministic removal of adjacent word/phrase repeats from rolling captions."""
    t = re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()
    if not t:
        return ""
    t = remove_adjacent_duplicate_words(t)
    t = remove_adjacent_duplicate_ngrams(t, min_n=2, max_n=8)
    t = remove_adjacent_duplicate_words(t)
    return re.sub(r"\s+", " ", t).strip()


def people_list_for_prompt() -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for person in list(current_people()) + list(former_people()):
        for label in (person.full_name, *person.all_labels):
            t = str(label or "").strip()
            if not t or t in seen:
                continue
            seen.add(t)
            parts.append(t)
    return ", ".join(parts) if parts else "(brak)"


def build_prompt(
    *,
    segment_text: str,
    channel_name: str = "",
    video_title: str = "",
    template: str | None = None,
) -> str:
    tpl = template if template is not None else load_prompt_template()
    return (
        tpl.replace("{channel_name}", channel_name or "(nieznany)")
        .replace("{video_title}", video_title or "(bez tytułu)")
        .replace("{people_list}", people_list_for_prompt())
        .replace("{segment_text}", segment_text or "")
    )


def _strip_code_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_cleanup_response(raw: str) -> dict[str, Any]:
    text = _strip_code_fences(raw)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("cleanup response is not a JSON object")
    cleaned = data.get("cleaned_text")
    if not isinstance(cleaned, str):
        raise ValueError("cleaned_text missing or not a string")
    corrections = data.get("corrections") or []
    if not isinstance(corrections, list):
        raise ValueError("corrections must be a list")
    key_sentences = data.get("key_sentences") or []
    if not isinstance(key_sentences, list):
        raise ValueError("key_sentences must be a list")
    return {
        "cleaned_text": cleaned,
        "corrections": corrections,
        "key_sentences": [s for s in key_sentences if isinstance(s, str)],
    }


def _char_len(text: str) -> int:
    return len((text or "").replace("\r\n", "\n"))


def strong_jaga_terms_in_text(text: str) -> list[str]:
    found: list[str] = []
    for term in sorted(STRONG_JAGA_TERMS, key=len, reverse=True):
        if term_in_text(term, text or ""):
            found.append(term)
    return found


def all_people_surnames_folded() -> set[str]:
    out: set[str] = set()
    for person in load_people():
        for label in person.all_labels:
            folded = fold_polish(label)
            if folded:
                out.add(folded)
        surname = fold_polish(person.surname)
        if surname:
            out.add(surname)
    return out


def normalize_sentence_for_match(text: str) -> str:
    t = (text or "").replace("\xa0", " ")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"[\s.,;:!?…\"'«»]+$", "", t)
    t = re.sub(r"^[\s.,;:!?…\"'«»]+", "", t)
    return t


def sentence_in_cleaned(sentence: str, cleaned_text: str) -> bool:
    needle = normalize_sentence_for_match(sentence)
    hay = normalize_sentence_for_match(cleaned_text)
    if not needle or not hay:
        return False
    if needle in hay:
        return True
    needle_f = fold_polish(needle)
    hay_f = fold_polish(hay)
    return bool(needle_f) and needle_f in hay_f


def filter_key_sentences(key_sentences: list[str], cleaned_text: str) -> list[str]:
    kept: list[str] = []
    for s in key_sentences:
        s = (s or "").strip()
        if not s:
            continue
        if sentence_in_cleaned(s, cleaned_text):
            kept.append(s)
    return kept


def _from_in_original(frm: str, original_text: str) -> bool:
    if not frm:
        return False
    if term_in_text(frm, original_text):
        return True
    return fold_polish(frm) in fold_polish(original_text)


def validate_cleanup_result(
    *,
    original_text: str,
    cleaned_text: str,
    corrections: list[Any],
) -> tuple[bool, str]:
    """Return (ok, reason). Length checked vs preprocessed (deduped) original."""
    orig_len = _char_len(original_text)
    clean_len = _char_len(cleaned_text)
    if orig_len <= 0:
        return False, "empty_original"
    ratio = clean_len / orig_len
    if ratio < MIN_LENGTH_RATIO:
        return False, f"too_short:{ratio:.2f}"
    if ratio > MAX_LENGTH_RATIO:
        return False, f"too_long:{ratio:.2f}"

    for term in strong_jaga_terms_in_text(original_text):
        if not term_in_text(term, cleaned_text):
            return False, f"missing_strong_term:{term}"

    norm_corrections: list[dict[str, str]] = []
    for item in corrections:
        if not isinstance(item, dict):
            return False, "bad_correction_entry"
        frm = str(item.get("from") or "").strip()
        to = str(item.get("to") or "").strip()
        if not frm:
            return False, "empty_correction_from"
        if not _from_in_original(frm, original_text):
            return False, f"correction_from_not_in_original:{frm}"
        norm_corrections.append({"from": frm, "to": to})

    correction_tos = {fold_polish(c["to"]) for c in norm_corrections if c.get("to")}
    for surname in all_people_surnames_folded():
        if len(surname) < 3:
            continue
        if not term_in_text(surname, cleaned_text):
            continue
        if term_in_text(surname, original_text):
            continue
        if surname in correction_tos:
            continue
        if any(surname in fold_polish(c["to"]) for c in norm_corrections):
            continue
        return False, f"invented_person:{surname}"

    return True, "ok"


def _extract_retry_delay_seconds(message: str) -> float | None:
    # Google often embeds retryDelay: "12s" or RetryInfo details.
    m = re.search(r"retry[_ ]?delay[\"'=\s:]*([0-9]+(?:\.[0-9]+)?)s?", message, re.I)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    m2 = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?([0-9]+(?:\.[0-9]+)?)s?", message, re.I)
    if m2:
        try:
            return float(m2.group(1))
        except ValueError:
            return None
    return None


def classify_gemini_error(exc: BaseException, *, model: str) -> GeminiAPIError:
    """Map provider exceptions to a short reason (no API key / no full body)."""
    cls = type(exc).__name__
    msg = str(exc) or cls
    # Never leak secrets if a key somehow appears in the message.
    msg = re.sub(r"(AIza[0-9A-Za-z_-]{10,})", "[REDACTED]", msg)
    compact = " ".join(msg.split())
    if len(compact) > 220:
        compact = compact[:217] + "..."

    upper = compact.upper()
    code_m = re.search(r"\b(429|503|404|500|400)\b", compact)
    http_code = code_m.group(1) if code_m else None

    daily = bool(
        re.search(r"daily|per[_ ]?day|quota.*day|exceeded your.*quota", compact, re.I)
        or ("RESOURCE_EXHAUSTED" in upper and "DAY" in upper)
    )
    if daily or (
        "RESOURCE_EXHAUSTED" in upper
        and re.search(r"GenerateRequestsPerDay|PerDay|free_tier.*day", compact, re.I)
    ):
        return GeminiAPIError(
            "daily_quota",
            retryable=False,
            daily_quota=True,
        )

    not_found = http_code == "404" or (
        "NOT_FOUND" in upper and ("MODEL" in upper or model.lower() in compact.lower())
    )
    if not_found or (http_code == "404" and "MODEL" in upper):
        return GeminiAPIError(
            f"404 NOT_FOUND model={model}",
            retryable=False,
            model_not_found=True,
        )

    retry_after = _extract_retry_delay_seconds(compact)
    if http_code == "429" or "RESOURCE_EXHAUSTED" in upper or "RATE" in upper:
        label = http_code or "429"
        reason = f"{cls}: {label} RESOURCE_EXHAUSTED"
        if "RESOURCE_EXHAUSTED" not in upper and http_code == "429":
            reason = f"{cls}: 429"
        return GeminiAPIError(
            reason[:180],
            retryable=True,
            retry_after=retry_after,
        )
    if http_code == "503" or "UNAVAILABLE" in upper:
        return GeminiAPIError(
            f"{cls}: {http_code or '503'} UNAVAILABLE",
            retryable=True,
            retry_after=retry_after,
        )

    short = f"{cls}: {compact}"
    return GeminiAPIError(short[:180], retryable=False)


class RequestPacer:
    """Enforce average spacing between API calls (free-tier RPM)."""

    def __init__(self, requests_per_minute: float) -> None:
        rpm = max(float(requests_per_minute or 8), 0.1)
        self.min_interval = 60.0 / rpm
        self._last = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        if self._last > 0:
            delay = self.min_interval - (now - self._last)
            if delay > 0:
                time.sleep(delay)
        self._last = time.monotonic()


class GeminiCleanupProvider:
    """Thin Gemini wrapper; can be replaced in tests."""

    def __init__(self, model: str, temperature: float = 0.2, api_key: str | None = None) -> None:
        self.model = model
        self.temperature = temperature
        self.api_key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()

    def generate(self, prompt: str) -> str:
        if not self.api_key:
            raise GeminiAPIError("GEMINI_API_KEY is not set", retryable=False)
        from google import genai
        from google.genai import types

        try:
            client = genai.Client(api_key=self.api_key)
            response = client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=self.temperature,
                    response_mime_type="application/json",
                ),
            )
        except Exception as exc:  # noqa: BLE001
            raise classify_gemini_error(exc, model=self.model) from exc
        text = getattr(response, "text", None)
        if not text:
            raise GeminiAPIError("empty Gemini response", retryable=False)
        return text


def ensure_segment_cleanups_table(conn) -> None:
    """Idempotent DDL (also applied from init_db / schema.sql)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS segment_cleanups (
            segment_id INTEGER PRIMARY KEY,
            cleaned_text TEXT,
            corrections_json TEXT,
            key_sentences_json TEXT,
            model TEXT,
            prompt_version TEXT,
            input_hash TEXT,
            status TEXT NOT NULL DEFAULT 'ok',
            summary_status TEXT,
            summary_reason TEXT,
            reason TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (segment_id) REFERENCES transcript_segments(segment_id)
        )
        """
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(segment_cleanups)").fetchall()}
    for col, ddl in (
        ("key_sentences_json", "ALTER TABLE segment_cleanups ADD COLUMN key_sentences_json TEXT"),
        ("summary_status", "ALTER TABLE segment_cleanups ADD COLUMN summary_status TEXT"),
        ("summary_reason", "ALTER TABLE segment_cleanups ADD COLUMN summary_reason TEXT"),
        ("reason", "ALTER TABLE segment_cleanups ADD COLUMN reason TEXT"),
        ("attempts", "ALTER TABLE segment_cleanups ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in cols:
            conn.execute(ddl)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_segment_cleanups_status ON segment_cleanups(status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_segment_cleanups_hash "
        "ON segment_cleanups(input_hash, prompt_version)"
    )


def _existing_cleanup(conn, segment_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT segment_id, input_hash, prompt_version, status, attempts, reason
        FROM segment_cleanups WHERE segment_id = ?
        """,
        (segment_id,),
    ).fetchone()
    if not row:
        return None
    if hasattr(row, "keys"):
        return {
            "segment_id": row["segment_id"],
            "input_hash": row["input_hash"],
            "prompt_version": row["prompt_version"],
            "status": row["status"],
            "attempts": int(row["attempts"] or 0),
            "reason": row["reason"],
        }
    return {
        "segment_id": row[0],
        "input_hash": row[1],
        "prompt_version": row[2],
        "status": row[3],
        "attempts": int(row[4] or 0),
        "reason": row[5],
    }


def should_skip_existing(
    existing: dict[str, Any] | None,
    *,
    input_hash: str,
    prompt_version: str,
    force: bool,
) -> bool:
    """Skip when unchanged ok/failed_validation; always retry error."""
    if force or not existing:
        return False
    if existing.get("input_hash") != input_hash:
        return False
    if existing.get("prompt_version") != prompt_version:
        return False
    status = existing.get("status")
    if status == "ok":
        return True
    if status == "failed_validation":
        return True
    # error / other → retry
    return False


def upsert_cleanup(
    conn,
    *,
    segment_id: int,
    cleaned_text: str | None,
    corrections: list[dict[str, str]] | None,
    key_sentences: list[str] | None,
    model: str,
    prompt_version: str,
    input_hash: str,
    status: str,
    summary_status: str | None,
    summary_reason: str | None = None,
    reason: str | None = None,
    attempts: int = 0,
) -> None:
    now = _utc_now()
    conn.execute(
        """
        INSERT INTO segment_cleanups (
            segment_id, cleaned_text, corrections_json, key_sentences_json,
            model, prompt_version, input_hash, status, summary_status,
            summary_reason, reason, attempts, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(segment_id) DO UPDATE SET
            cleaned_text = excluded.cleaned_text,
            corrections_json = excluded.corrections_json,
            key_sentences_json = excluded.key_sentences_json,
            model = excluded.model,
            prompt_version = excluded.prompt_version,
            input_hash = excluded.input_hash,
            status = excluded.status,
            summary_status = excluded.summary_status,
            summary_reason = excluded.summary_reason,
            reason = excluded.reason,
            attempts = excluded.attempts,
            created_at = excluded.created_at
        """,
        (
            int(segment_id),
            cleaned_text,
            json.dumps(corrections or [], ensure_ascii=False),
            json.dumps(key_sentences or [], ensure_ascii=False),
            model,
            prompt_version,
            input_hash,
            status,
            summary_status,
            summary_reason,
            reason,
            int(attempts),
            now,
        ),
    )


def process_segment_cleanup(
    *,
    original_text: str,
    provider: Any,
    model: str,
    prompt_version: str,
    channel_name: str = "",
    video_title: str = "",
    dry_run: bool = False,
    max_retries: int = 3,
    pacer: RequestPacer | None = None,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Run cleanup for one segment. Retries 429/503 up to max_retries attempts."""
    ih = input_hash_for_text(original_text)
    prepped = dedupe_rolling_captions(original_text)
    prompt = build_prompt(
        segment_text=prepped,
        channel_name=channel_name,
        video_title=video_title,
    )
    if dry_run:
        return {
            "status": "dry_run",
            "summary_status": None,
            "summary_reason": None,
            "cleaned_text": None,
            "corrections": [],
            "key_sentences": [],
            "input_hash": ih,
            "prompt_version": prompt_version,
            "model": model,
            "reason": "dry_run",
            "attempts": 0,
            "abort_stream": None,
        }

    attempts = 0
    last_error_reason = "error"
    max_attempts = max(1, int(max_retries))

    while attempts < max_attempts:
        attempts += 1
        if pacer is not None:
            pacer.wait()
        try:
            raw = provider.generate(prompt)
            parsed = parse_cleanup_response(raw)
            break
        except GeminiAPIError as exc:
            last_error_reason = exc.reason
            if exc.model_not_found:
                return {
                    "status": "error",
                    "summary_status": None,
                    "summary_reason": None,
                    "cleaned_text": None,
                    "corrections": [],
                    "key_sentences": [],
                    "input_hash": ih,
                    "prompt_version": prompt_version,
                    "model": model,
                    "reason": (
                        f"model {model} niedostępny – zmień model w config/ai.yaml "
                        f"(lub config/cleanup.yaml)"
                    ),
                    "attempts": attempts,
                    "abort_stream": "model_not_found",
                }
            if exc.daily_quota:
                return {
                    "status": "error",
                    "summary_status": None,
                    "summary_reason": None,
                    "cleaned_text": None,
                    "corrections": [],
                    "key_sentences": [],
                    "input_hash": ih,
                    "prompt_version": prompt_version,
                    "model": model,
                    "reason": "daily_quota",
                    "attempts": attempts,
                    "abort_stream": "daily_quota",
                }
            if exc.retryable and attempts < max_attempts:
                wait_s = exc.retry_after
                if wait_s is None:
                    wait_s = min(60.0, 2.0 ** (attempts - 1))
                sleep_fn(float(wait_s))
                continue
            return {
                "status": "error",
                "summary_status": None,
                "summary_reason": None,
                "cleaned_text": None,
                "corrections": [],
                "key_sentences": [],
                "input_hash": ih,
                "prompt_version": prompt_version,
                "model": model,
                "reason": last_error_reason,
                "attempts": attempts,
                "abort_stream": None,
            }
        except Exception as exc:  # noqa: BLE001
            gem = classify_gemini_error(exc, model=model)
            last_error_reason = gem.reason
            if gem.model_not_found:
                return {
                    "status": "error",
                    "summary_status": None,
                    "summary_reason": None,
                    "cleaned_text": None,
                    "corrections": [],
                    "key_sentences": [],
                    "input_hash": ih,
                    "prompt_version": prompt_version,
                    "model": model,
                    "reason": (
                        f"model {model} niedostępny – zmień model w config/ai.yaml "
                        f"(lub config/cleanup.yaml)"
                    ),
                    "attempts": attempts,
                    "abort_stream": "model_not_found",
                }
            if gem.daily_quota:
                return {
                    "status": "error",
                    "summary_status": None,
                    "summary_reason": None,
                    "cleaned_text": None,
                    "corrections": [],
                    "key_sentences": [],
                    "input_hash": ih,
                    "prompt_version": prompt_version,
                    "model": model,
                    "reason": "daily_quota",
                    "attempts": attempts,
                    "abort_stream": "daily_quota",
                }
            if gem.retryable and attempts < max_attempts:
                wait_s = gem.retry_after if gem.retry_after is not None else min(
                    60.0, 2.0 ** (attempts - 1)
                )
                sleep_fn(float(wait_s))
                continue
            return {
                "status": "error",
                "summary_status": None,
                "summary_reason": None,
                "cleaned_text": None,
                "corrections": [],
                "key_sentences": [],
                "input_hash": ih,
                "prompt_version": prompt_version,
                "model": model,
                "reason": last_error_reason,
                "attempts": attempts,
                "abort_stream": None,
            }
    else:
        return {
            "status": "error",
            "summary_status": None,
            "summary_reason": None,
            "cleaned_text": None,
            "corrections": [],
            "key_sentences": [],
            "input_hash": ih,
            "prompt_version": prompt_version,
            "model": model,
            "reason": last_error_reason,
            "attempts": attempts,
            "abort_stream": None,
        }

    cleaned = parsed["cleaned_text"]
    corrections: list[dict[str, str]] = []
    for item in parsed["corrections"]:
        if isinstance(item, dict):
            corrections.append(
                {
                    "from": str(item.get("from") or "").strip(),
                    "to": str(item.get("to") or "").strip(),
                }
            )

    # Validate length against deduped text (not raw DB original).
    ok, reason = validate_cleanup_result(
        original_text=prepped,
        cleaned_text=cleaned,
        corrections=corrections,
    )
    if not ok:
        return {
            "status": "failed_validation",
            "summary_status": None,
            "summary_reason": None,
            "cleaned_text": None,
            "corrections": corrections,
            "key_sentences": [],
            "input_hash": ih,
            "prompt_version": prompt_version,
            "model": model,
            "reason": reason,
            "attempts": attempts,
            "abort_stream": None,
        }

    key_raw = parsed.get("key_sentences") or []
    key_kept = filter_key_sentences(key_raw, cleaned)
    summary_reason = None
    if key_raw and not key_kept:
        summary_status = "failed_validation"
        summary_reason = "no_valid_key_sentences"
        key_sentences: list[str] = []
    elif not key_kept:
        summary_status = None
        key_sentences = []
    else:
        summary_status = "ok"
        key_sentences = key_kept

    return {
        "status": "ok",
        "summary_status": summary_status,
        "summary_reason": summary_reason,
        "cleaned_text": cleaned,
        "corrections": corrections,
        "key_sentences": key_sentences,
        "input_hash": ih,
        "prompt_version": prompt_version,
        "model": model,
        "reason": "ok" if not summary_reason else f"ok;summary:{summary_reason}",
        "attempts": attempts,
        "abort_stream": None,
    }


def clean_segments_for_video(
    conn,
    video_id: str,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    force: bool = False,
    provider: Any | None = None,
    config: dict[str, Any] | None = None,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Qualify and clean segments for one video. Returns stats dict."""
    cfg = config or load_cleanup_config()
    ensure_segment_cleanups_table(conn)

    empty_stats: dict[str, Any] = {
        "video_id": video_id,
        "skipped": True,
        "reason": None,
        "processed": 0,
        "qualified": 0,
        "ok": 0,
        "failed_validation": 0,
        "error": 0,
        "skipped_unchanged": 0,
        "not_qualified": 0,
        "reasons": {},
        "warning": None,
    }

    if not cfg.get("enabled", True) and not force:
        empty_stats["reason"] = "cleanup_disabled"
        return empty_stats

    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if provider is None and not api_key and not dry_run:
        empty_stats["reason"] = "GEMINI_API_KEY is not set"
        return empty_stats

    model = str(cfg.get("model") or load_gemini_model())
    prompt_version = str(cfg.get("prompt_version") or DEFAULT_PROMPT_VERSION)
    min_mentions = int(cfg.get("min_mentions", 2))
    max_per = int(cfg.get("max_segments_per_stream", 40))
    temperature = float(cfg.get("temperature", 0.2))
    rpm = float(cfg.get("requests_per_minute", 8))
    max_retries = int(cfg.get("max_retries", 3))

    if provider is None and not dry_run:
        provider = GeminiCleanupProvider(model=model, temperature=temperature)

    pacer = RequestPacer(rpm) if not dry_run else None
    terms = qualification_terms()
    video = conn.execute(
        "SELECT video_id, title, channel_name FROM videos WHERE video_id = ?",
        (video_id,),
    ).fetchone()
    if not video:
        raise SystemExit(f"Video not found: {video_id}")
    channel_name = (video["channel_name"] if hasattr(video, "keys") else video[2]) or ""
    video_title = (video["title"] if hasattr(video, "keys") else video[1]) or ""

    rows = conn.execute(
        """
        SELECT segment_id, text, is_jaga_related, relevance_score, start_seconds
        FROM transcript_segments
        WHERE video_id = ?
        ORDER BY start_seconds ASC
        """,
        (video_id,),
    ).fetchall()

    stats: dict[str, Any] = {
        "video_id": video_id,
        "skipped": False,
        "reason": None,
        "processed": 0,
        "qualified": 0,
        "ok": 0,
        "failed_validation": 0,
        "error": 0,
        "skipped_unchanged": 0,
        "not_qualified": 0,
        "reasons": {},
        "warning": None,
    }

    jaga_rows = [
        r
        for r in rows
        if int((r["is_jaga_related"] if hasattr(r, "keys") else r[2]) or 0) == 1
    ]
    for row in jaga_rows:
        text = (row["text"] if hasattr(row, "keys") else row[1]) or ""
        if not segment_qualifies(text, min_mentions=min_mentions, terms=terms):
            stats["not_qualified"] += 1

    cap = limit if limit is not None else max_per
    selected = select_cleanup_candidates(
        rows,
        min_mentions=min_mentions,
        max_segments=cap,
        terms=terms,
    )
    all_qualified = select_cleanup_candidates(
        rows,
        min_mentions=min_mentions,
        max_segments=10**9,
        terms=terms,
    )
    stats["qualified"] = len(all_qualified)

    reason_counts: dict[str, int] = {}
    abort_remaining = False
    abort_reason = "daily_quota"

    for idx, cand in enumerate(selected):
        segment_id = cand["segment_id"]
        text = cand["text"]
        ih = input_hash_for_text(text)
        existing = _existing_cleanup(conn, segment_id)

        if abort_remaining:
            prev_attempts = int((existing or {}).get("attempts") or 0)
            if not dry_run:
                upsert_cleanup(
                    conn,
                    segment_id=segment_id,
                    cleaned_text=None,
                    corrections=[],
                    key_sentences=[],
                    model=model,
                    prompt_version=prompt_version,
                    input_hash=ih,
                    status="error",
                    summary_status=None,
                    summary_reason=None,
                    reason=abort_reason,
                    attempts=prev_attempts,
                )
            stats["error"] += 1
            reason_counts[abort_reason] = reason_counts.get(abort_reason, 0) + 1
            continue

        if should_skip_existing(
            existing,
            input_hash=ih,
            prompt_version=prompt_version,
            force=force,
        ):
            stats["skipped_unchanged"] += 1
            continue

        prev_attempts = int((existing or {}).get("attempts") or 0)
        result = process_segment_cleanup(
            original_text=text,
            provider=provider,
            model=model,
            prompt_version=prompt_version,
            channel_name=channel_name,
            video_title=video_title,
            dry_run=dry_run,
            max_retries=max_retries,
            pacer=pacer,
            sleep_fn=sleep_fn,
        )
        stats["processed"] += 1
        status = result["status"]
        reason = str(result.get("reason") or status)
        attempts_total = prev_attempts + int(result.get("attempts") or 0)

        if status == "ok":
            stats["ok"] += 1
        elif status == "failed_validation":
            stats["failed_validation"] += 1
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        elif status == "error":
            stats["error"] += 1
            reason_counts[reason] = reason_counts.get(reason, 0) + 1

        abort = result.get("abort_stream")
        if abort == "model_not_found":
            if not dry_run:
                upsert_cleanup(
                    conn,
                    segment_id=segment_id,
                    cleaned_text=None,
                    corrections=result.get("corrections") or [],
                    key_sentences=[],
                    model=model,
                    prompt_version=prompt_version,
                    input_hash=ih,
                    status="error",
                    summary_status=None,
                    summary_reason=None,
                    reason=reason,
                    attempts=attempts_total,
                )
                # Mark remaining selected as same error without calling API.
                for rest in selected[idx + 1 :]:
                    rid = rest["segment_id"]
                    rtext = rest["text"]
                    rih = input_hash_for_text(rtext)
                    re_ex = _existing_cleanup(conn, rid)
                    if should_skip_existing(
                        re_ex,
                        input_hash=rih,
                        prompt_version=prompt_version,
                        force=force,
                    ):
                        stats["skipped_unchanged"] += 1
                        continue
                    upsert_cleanup(
                        conn,
                        segment_id=rid,
                        cleaned_text=None,
                        corrections=[],
                        key_sentences=[],
                        model=model,
                        prompt_version=prompt_version,
                        input_hash=rih,
                        status="error",
                        summary_status=None,
                        summary_reason=None,
                        reason=reason,
                        attempts=int((re_ex or {}).get("attempts") or 0),
                    )
                    stats["error"] += 1
                    reason_counts[reason] = reason_counts.get(reason, 0) + 1
                conn.commit()
            stats["reasons"] = reason_counts
            stats["warning"] = reason
            stats["reason"] = reason
            _print_summary(stats)
            return stats

        if abort == "daily_quota":
            abort_remaining = True
            abort_reason = "daily_quota"
            stats["warning"] = (
                "Wyczerpany dzienny limit Gemini — przerwano pozostałe segmenty (daily_quota)."
            )

        if dry_run:
            continue

        upsert_cleanup(
            conn,
            segment_id=segment_id,
            cleaned_text=result.get("cleaned_text"),
            corrections=result.get("corrections") or [],
            key_sentences=result.get("key_sentences") or [],
            model=model,
            prompt_version=prompt_version,
            input_hash=ih,
            status=status if status != "dry_run" else "error",
            summary_status=result.get("summary_status"),
            summary_reason=result.get("summary_reason"),
            reason=reason,
            attempts=attempts_total,
        )

    if not dry_run:
        conn.commit()
    stats["reasons"] = reason_counts
    _print_summary(stats)
    return stats


def _print_summary(stats: dict[str, Any]) -> None:
    """Human-readable summary for workflow job logs."""
    lines = [
        f"cleanup summary video_id={stats.get('video_id')}: "
        f"ok={stats.get('ok', 0)} failed_validation={stats.get('failed_validation', 0)} "
        f"error={stats.get('error', 0)} skipped_unchanged={stats.get('skipped_unchanged', 0)} "
        f"processed={stats.get('processed', 0)} qualified={stats.get('qualified', 0)}",
    ]
    reasons = stats.get("reasons") or {}
    if reasons:
        parts = [f"{k}×{v}" for k, v in sorted(reasons.items(), key=lambda x: (-x[1], x[0]))]
        lines.append("reasons: " + ", ".join(parts))
    if stats.get("warning"):
        lines.append(f"WARNING: {stats['warning']}")
    text = "\n".join(lines)
    print(text, file=sys.stderr)
    logger.info("%s", text.replace("\n", " | "))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean transcript segments with Gemini")
    parser.add_argument("--video-id", required=True, help="YouTube video id")
    parser.add_argument("--limit", type=int, default=None, help="Max segments to clean")
    parser.add_argument("--dry-run", action="store_true", help="Qualify only / no API / no write")
    parser.add_argument("--force", action="store_true", help="Re-run even if hash matches")
    parser.add_argument("--db", default=None, help="Override DB path (sets JAGA_DB_PATH)")
    args = parser.parse_args(argv)

    if args.db:
        os.environ["JAGA_DB_PATH"] = str(Path(args.db))

    conn = connect_db()
    try:
        stats = clean_segments_for_video(
            conn,
            args.video_id,
            limit=args.limit,
            dry_run=args.dry_run,
            force=args.force,
        )
    finally:
        conn.close()

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if stats.get("skipped") and stats.get("reason"):
        if "GEMINI_API_KEY" in str(stats["reason"]):
            print(f"SKIP: {stats['reason']}", file=sys.stderr)
            return 0
        if stats["reason"] == "cleanup_disabled":
            print("SKIP: cleanup disabled in config", file=sys.stderr)
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
