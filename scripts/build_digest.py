#!/usr/bin/env python3
"""Build daily digest „Co mówiono o Jadze” from cleaned key sentences."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from ai_config import load_gemini_model  # noqa: E402
from common import CONFIG_DIR, connect_db, setup_logging  # noqa: E402
from term_disambiguation import fold_polish  # noqa: E402

logger = setup_logging("build_digest")

DIGEST_CONFIG_PATH = CONFIG_DIR / "digest.yaml"
PROMPT_PATH = CONFIG_DIR / "prompts" / "digest_topics.md"
DEFAULT_TZ = "Europe/Warsaw"


def _utc_now() -> str:
    return datetime.now(ZoneInfo("UTC")).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_digest_config(path: Path | None = None) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    cfg_path = path or DIGEST_CONFIG_PATH
    if cfg_path.is_file():
        with cfg_path.open(encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if isinstance(loaded, dict):
            raw = loaded
    tz_name = str(raw.get("timezone") or DEFAULT_TZ).strip() or DEFAULT_TZ
    scan_times = raw.get("scan_times") or ["20:00", "22:00"]
    if not isinstance(scan_times, list):
        scan_times = ["20:00", "22:00"]
    scan_times = [str(x).strip() for x in scan_times if str(x).strip()]
    return {
        "min_materials": int(raw.get("min_materials", 3) or 3),
        "run_time": str(raw.get("run_time") or "23:00").strip() or "23:00",
        "scan_times": scan_times,
        "timezone": tz_name,
        "max_topics": int(raw.get("max_topics", 6) or 6),
        "max_title_words": int(raw.get("max_title_words", 6) or 6),
        "snippet_radius": int(raw.get("snippet_radius", 200) or 200),
        "max_stream_retries": int(raw.get("max_stream_retries", 3) or 3),
    }


def warsaw_today(cfg: dict[str, Any] | None = None) -> date:
    cfg = cfg or load_digest_config()
    return datetime.now(ZoneInfo(cfg["timezone"])).date()


def date_to_yyyymmdd(d: date) -> str:
    return d.strftime("%Y%m%d")


def parse_digest_date(value: str | None, cfg: dict[str, Any]) -> date:
    if not value:
        return warsaw_today(cfg)
    s = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return date.fromisoformat(s)
    if re.fullmatch(r"\d{8}", s):
        return date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
    raise SystemExit(f"Invalid --date: {value}")


def ensure_digests_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS digests (
            digest_date TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            materials_count INTEGER NOT NULL DEFAULT 0,
            content_json TEXT,
            model TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_digests_created_at ON digests(created_at)"
    )


def _matched_terms_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    if not s:
        return []
    try:
        val = json.loads(s)
    except (TypeError, ValueError):
        return [p.strip() for p in s.split(",") if p.strip()]
    if isinstance(val, dict):
        out: list[str] = []
        for key in ("strong", "weak"):
            for t in val.get(key) or []:
                t = str(t).strip()
                if t and t not in out:
                    out.append(t)
        return out
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    return [s]


def snippet_around_hit(text: str, terms: list[str], radius: int = 200) -> str:
    raw = text or ""
    if not raw:
        return ""
    folded = fold_polish(raw)
    best = -1
    best_end = -1
    for term in terms:
        needle = fold_polish(term.strip())
        if len(needle) < 2:
            continue
        pattern = r"(?<!\w)" + re.escape(needle) + r"(?!\w)"
        m = re.search(pattern, folded)
        if not m:
            continue
        if best < 0 or m.start() < best:
            best = m.start()
            best_end = m.end()
    if best < 0:
        head = raw[: min(len(raw), radius * 2)]
        return head + ("…" if len(raw) > len(head) else "")
    a = max(0, best - radius)
    b = min(len(raw), best_end + radius)
    while a > 0 and raw[a] and not raw[a].isspace():
        a -= 1
    while b < len(raw) and raw[b] and not raw[b].isspace():
        b += 1
    prefix = "…" if a > 0 else ""
    suffix = "…" if b < len(raw) else ""
    return prefix + raw[a:b].strip() + suffix


def estimate_hit_seconds(
    text: str, start: float, end: float, terms: list[str]
) -> float:
    start = float(start or 0)
    end = float(end or start)
    if end < start:
        end = start
    folded = fold_polish(text or "")
    for term in terms:
        needle = fold_polish(term.strip())
        if len(needle) < 2:
            continue
        m = re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", folded)
        if m:
            frac = m.start() / max(len(folded), 1)
            return start + frac * (end - start)
    return start + (end - start) / 2.0


def _fetch_day_materials(conn, yyyymmdd: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT v.video_id, v.title, v.channel_name, v.upload_date, v.url
        FROM videos v
        WHERE v.source_kind = 'streams'
          AND v.upload_date = ?
          AND EXISTS (
            SELECT 1 FROM transcript_segments ts
            WHERE ts.video_id = v.video_id AND ts.is_jaga_related = 1
          )
        ORDER BY v.channel_name COLLATE NOCASE, v.video_id
        """,
        (yyyymmdd,),
    ).fetchall()
    return [dict(r) for r in rows]


def _sentences_for_video(
    conn,
    video_id: str,
    *,
    snippet_radius: int,
    id_prefix: str,
    late: bool = False,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.segment_id, s.video_id, s.text, s.start_seconds, s.end_seconds,
               s.matched_terms, s.start_time,
               v.channel_name, v.title, v.url,
               sc.cleaned_text, sc.status AS cleanup_status,
               sc.summary_status, sc.key_sentences_json
        FROM transcript_segments s
        JOIN videos v ON v.video_id = s.video_id
        LEFT JOIN segment_cleanups sc ON sc.segment_id = s.segment_id
        WHERE s.video_id = ? AND s.is_jaga_related = 1
        ORDER BY s.start_seconds ASC
        """,
        (video_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    n = 0
    for r in rows:
        terms = _matched_terms_list(r["matched_terms"])
        start = float(r["start_seconds"] or 0)
        end = float(r["end_seconds"] or start)
        hit = estimate_hit_seconds(r["text"] or "", start, end, terms)
        keys: list[str] = []
        uncleaned = True
        if (r["cleanup_status"] or "") == "ok" and (r["summary_status"] or "") == "ok":
            try:
                parsed = json.loads(r["key_sentences_json"] or "[]")
                if isinstance(parsed, list):
                    keys = [str(x).strip() for x in parsed if str(x).strip()]
            except (TypeError, ValueError):
                keys = []
            if keys:
                uncleaned = False
        if keys:
            texts = keys
        else:
            snip = snippet_around_hit(r["text"] or "", terms, radius=snippet_radius)
            if not snip.strip():
                continue
            texts = [snip]
        for t in texts:
            n += 1
            sid = f"{id_prefix}{n}"
            out.append(
                {
                    "id": sid,
                    "text": t,
                    "segment_id": int(r["segment_id"]),
                    "video_id": video_id,
                    "channel_name": r["channel_name"] or "Nieznany kanał",
                    "title": r["title"] or "(bez tytułu)",
                    "start_seconds": start,
                    "hit_seconds": hit,
                    "youtube_url": (
                        f"https://www.youtube.com/watch?v={video_id}&t={int(hit)}s"
                    ),
                    "matched_terms": terms,
                    "uncleaned": uncleaned,
                    "late_addendum": late,
                }
            )
    return out


def collect_digest_sentences(
    conn,
    digest_day: date,
    cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (today_materials, today_sentences, late_materials, late_sentences)."""
    ymd = date_to_yyyymmdd(digest_day)
    yesterday = digest_day - timedelta(days=1)
    y_ymd = date_to_yyyymmdd(yesterday)
    radius = int(cfg["snippet_radius"])

    today_materials = _fetch_day_materials(conn, ymd)
    today_sentences: list[dict[str, Any]] = []
    for i, mat in enumerate(today_materials):
        today_sentences.extend(
            _sentences_for_video(
                conn,
                mat["video_id"],
                snippet_radius=radius,
                id_prefix=f"t{i}_",
                late=False,
            )
        )

    # Late addendum: yesterday streams processed / with cleanup after previous digest.
    prev = conn.execute(
        "SELECT created_at FROM digests WHERE digest_date = ?",
        (yesterday.isoformat(),),
    ).fetchone()
    late_materials: list[dict[str, Any]] = []
    late_sentences: list[dict[str, Any]] = []
    if prev:
        created_at = prev["created_at"] if hasattr(prev, "keys") else prev[0]
        y_mats = _fetch_day_materials(conn, y_ymd)
        for i, mat in enumerate(y_mats):
            # Consider late if any jaga segment cleanup was created after previous digest,
            # or segment itself created after digest (fallback: any cleanup after).
            late_hit = conn.execute(
                """
                SELECT 1
                FROM transcript_segments s
                LEFT JOIN segment_cleanups sc ON sc.segment_id = s.segment_id
                WHERE s.video_id = ? AND s.is_jaga_related = 1
                  AND (
                    (sc.created_at IS NOT NULL AND sc.created_at > ?)
                    OR (s.created_at IS NOT NULL AND s.created_at > ?)
                  )
                LIMIT 1
                """,
                (mat["video_id"], created_at, created_at),
            ).fetchone()
            if not late_hit:
                continue
            # Only include if this video was NOT already covered in yesterday's digest content.
            if _video_in_digest_content(conn, yesterday.isoformat(), mat["video_id"]):
                # Still allow if cleanup happened after digest (new sentences)
                pass
            late_materials.append(mat)
            late_sentences.extend(
                _sentences_for_video(
                    conn,
                    mat["video_id"],
                    snippet_radius=radius,
                    id_prefix=f"l{i}_",
                    late=True,
                )
            )
    return today_materials, today_sentences, late_materials, late_sentences


def _video_in_digest_content(conn, digest_date_iso: str, video_id: str) -> bool:
    row = conn.execute(
        "SELECT content_json FROM digests WHERE digest_date = ?",
        (digest_date_iso,),
    ).fetchone()
    if not row:
        return False
    raw = row["content_json"] if hasattr(row, "keys") else row[0]
    if not raw:
        return False
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return False
    for topic in data.get("topics") or []:
        for s in topic.get("sentences") or []:
            if str(s.get("video_id")) == video_id:
                return True
    for s in data.get("late_sentences") or []:
        if str(s.get("video_id")) == video_id:
            return True
    for m in data.get("materials") or []:
        if str(m.get("video_id")) == video_id:
            return True
    return False


def validate_topics_assignment(
    topics_raw: list[Any],
    valid_ids: set[str],
    *,
    max_topics: int,
    max_title_words: int,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Return (normalized topics, orphan ids). Invalid ids / duplicates dropped."""
    used: set[str] = set()
    topics: list[dict[str, Any]] = []
    for item in topics_raw:
        if len(topics) >= max_topics:
            break
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        words = title.split()
        if len(words) > max_title_words:
            title = " ".join(words[:max_title_words])
        ids_in = item.get("sentence_ids") or []
        if not isinstance(ids_in, list):
            continue
        kept: list[str] = []
        for sid in ids_in:
            sid = str(sid).strip()
            if sid not in valid_ids or sid in used:
                continue
            used.add(sid)
            kept.append(sid)
        if not kept:
            continue
        topics.append({"title": title, "sentence_ids": kept})
    orphans = valid_ids - used
    return topics, orphans


def group_by_stream(sentences: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fallback grouping: one topic per stream (channel + title short)."""
    by_video: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for s in sentences:
        vid = s["video_id"]
        if vid not in by_video:
            by_video[vid] = []
            order.append(vid)
        by_video[vid].append(s)
    topics: list[dict[str, Any]] = []
    for vid in order:
        group = by_video[vid]
        channel = group[0].get("channel_name") or "Stream"
        title = f"{channel}"
        # Keep ≤ 6 words
        title = " ".join(title.split()[:6])
        topics.append(
            {
                "title": title,
                "sentence_ids": [s["id"] for s in group],
            }
        )
    return topics


def materialize_topics(
    topic_defs: list[dict[str, Any]],
    sentences_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    topics_out: list[dict[str, Any]] = []
    for td in topic_defs:
        sents = [sentences_by_id[i] for i in td["sentence_ids"] if i in sentences_by_id]
        sents.sort(
            key=lambda s: (
                (s.get("channel_name") or "").lower(),
                float(s.get("hit_seconds") or s.get("start_seconds") or 0),
            )
        )
        topics_out.append({"title": td["title"], "sentences": sents})
    topics_out.sort(key=lambda t: (-len(t["sentences"]), t["title"].lower()))
    return topics_out


def call_gemini_topics(
    sentences: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    model: str,
    provider: Any | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Return (topics, error_reason). topics None → use fallback."""
    if not sentences:
        return [], None
    payload = [{"id": s["id"], "text": s["text"]} for s in sentences]
    tpl = PROMPT_PATH.read_text(encoding="utf-8")
    prompt = (
        tpl.replace("{max_topics}", str(cfg["max_topics"]))
        .replace("{max_title_words}", str(cfg["max_title_words"]))
        .replace("{sentences_json}", json.dumps(payload, ensure_ascii=False, indent=2))
    )
    try:
        if provider is not None:
            raw = provider.generate(prompt)
        else:
            api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
            if not api_key:
                return None, "GEMINI_API_KEY is not set"
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                ),
            )
            raw = getattr(response, "text", None) or ""
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        data = json.loads(text)
        topics = data.get("topics") if isinstance(data, dict) else None
        if not isinstance(topics, list):
            return None, "bad_topics_payload"
        return topics, None
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"[:180]


def build_digest_for_date(
    conn,
    digest_day: date,
    *,
    force: bool = False,
    dry_run: bool = False,
    provider: Any | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = config or load_digest_config()
    ensure_digests_table(conn)
    digest_date = digest_day.isoformat()
    existing = conn.execute(
        "SELECT digest_date, status FROM digests WHERE digest_date = ?",
        (digest_date,),
    ).fetchone()
    if existing and not force and not dry_run:
        return {
            "digest_date": digest_date,
            "skipped": True,
            "reason": "already_exists",
            "status": existing["status"] if hasattr(existing, "keys") else existing[1],
        }

    today_materials, today_sentences, late_materials, late_sentences = (
        collect_digest_sentences(conn, digest_day, cfg)
    )
    min_m = int(cfg["min_materials"])
    materials_count = len(today_materials)
    run_time = cfg["run_time"]
    model = load_gemini_model()

    if materials_count < min_m:
        late_by_id_ins = {s["id"]: s for s in late_sentences}
        late_topics_ins = (
            materialize_topics(group_by_stream(late_sentences), late_by_id_ins)
            if late_sentences
            else []
        )
        content = {
            "materials": [
                {
                    "video_id": m["video_id"],
                    "title": m["title"],
                    "channel_name": m["channel_name"],
                    "url": m.get("url"),
                }
                for m in today_materials
            ],
            "materials_count": materials_count,
            "min_materials": min_m,
            "message": f"{materials_count}/{min_m}",
            "run_time": run_time,
            "scan_times": cfg["scan_times"],
            "late_section_title": f"Dopisane po {run_time} (wczoraj)",
            "late_materials": [
                {
                    "video_id": m["video_id"],
                    "title": m["title"],
                    "channel_name": m["channel_name"],
                }
                for m in late_materials
            ],
            "late_topics": late_topics_ins,
            "topics": [],
            "sentence_count": 0,
        }
        result = {
            "digest_date": digest_date,
            "status": "insufficient",
            "materials_count": materials_count,
            "content": content,
            "model": None,
            "skipped": False,
        }
        if not dry_run:
            _upsert_digest(
                conn,
                digest_date=digest_date,
                status="insufficient",
                materials_count=materials_count,
                content=content,
                model=None,
            )
        return result

    by_id = {s["id"]: s for s in today_sentences}
    valid_ids = set(by_id)
    status = "ok"
    err = None
    raw_topics, err = call_gemini_topics(
        today_sentences, cfg, model=model, provider=provider
    )
    if raw_topics is None:
        status = "ok_fallback"
        topic_defs = group_by_stream(today_sentences)
    else:
        topic_defs, orphans = validate_topics_assignment(
            raw_topics,
            valid_ids,
            max_topics=int(cfg["max_topics"]),
            max_title_words=int(cfg["max_title_words"]),
        )
        if orphans:
            topic_defs.append(
                {"title": "Inne", "sentence_ids": sorted(orphans)}
            )
        if not topic_defs:
            status = "ok_fallback"
            topic_defs = group_by_stream(today_sentences)

    topics = materialize_topics(topic_defs, by_id)

    # Late section: stream grouping only
    late_by_id = {s["id"]: s for s in late_sentences}
    late_defs = group_by_stream(late_sentences) if late_sentences else []
    late_topics = materialize_topics(late_defs, late_by_id)

    content = {
        "materials": [
            {
                "video_id": m["video_id"],
                "title": m["title"],
                "channel_name": m["channel_name"],
                "url": m.get("url"),
            }
            for m in today_materials
        ],
        "materials_count": materials_count,
        "min_materials": min_m,
        "run_time": run_time,
        "scan_times": cfg["scan_times"],
        "sentence_count": len(today_sentences),
        "topics": topics,
        "late_section_title": f"Dopisane po {run_time} (wczoraj)",
        "late_materials": [
            {
                "video_id": m["video_id"],
                "title": m["title"],
                "channel_name": m["channel_name"],
            }
            for m in late_materials
        ],
        "late_topics": late_topics,
        "fallback_reason": err if status == "ok_fallback" else None,
    }
    result = {
        "digest_date": digest_date,
        "status": status,
        "materials_count": materials_count,
        "content": content,
        "model": model if status == "ok" else (model if status == "ok_fallback" else None),
        "skipped": False,
    }
    if status == "ok_fallback":
        result["model"] = None
    if not dry_run:
        _upsert_digest(
            conn,
            digest_date=digest_date,
            status=status,
            materials_count=materials_count,
            content=content,
            model=result["model"],
        )
    return result


def _upsert_digest(
    conn,
    *,
    digest_date: str,
    status: str,
    materials_count: int,
    content: dict[str, Any],
    model: str | None,
) -> None:
    now = _utc_now()
    conn.execute(
        """
        INSERT INTO digests (digest_date, status, materials_count, content_json, model, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(digest_date) DO UPDATE SET
            status = excluded.status,
            materials_count = excluded.materials_count,
            content_json = excluded.content_json,
            model = excluded.model,
            created_at = excluded.created_at
        """,
        (
            digest_date,
            status,
            int(materials_count),
            json.dumps(content, ensure_ascii=False),
            model,
            now,
        ),
    )
    conn.commit()


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")

    parser = argparse.ArgumentParser(description="Build daily Jaga digest")
    parser.add_argument("--date", default=None, help="YYYY-MM-DD (Warsaw day)")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db", default=None)
    args = parser.parse_args(argv)

    if args.db:
        os.environ["JAGA_DB_PATH"] = str(Path(args.db))

    cfg = load_digest_config()
    day = parse_digest_date(args.date, cfg)
    conn = connect_db()
    try:
        result = build_digest_for_date(
            conn, day, force=args.force, dry_run=args.dry_run, config=cfg
        )
    finally:
        conn.close()

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
