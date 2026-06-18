"""Video workflow status, job tracking, and step logic for Jaga Desk."""
from __future__ import annotations

import json
import os
import re
import subprocess
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

from common import connect_db

GEMINI_API_KEY_ENV = "GEMINI_API_KEY"
GEMINI_MISSING_MESSAGE = (
    "GEMINI_API_KEY missing. Add it to .env or export it before starting panel."
)
LIVE_EVENT_DEFERRED_MESSAGE = (
    "Live event has not started yet. Try again after it starts or after it ends."
)

WORKFLOW_STEPS = (
    ("discovery", "Discovery"),
    ("subtitles", "Subtitles"),
    ("parsed", "Parse"),
    ("segmented", "Segment"),
    ("claims", "Claims"),
)

STEP_LABELS = {k: v for k, v in WORKFLOW_STEPS}

GLOBAL_VIDEO_ID = "__global__"
DISCOVER_STEP = "discover"

DEFERRED_TRANSCRIPT_STATUSES = {
    "download_deferred": ("subtitles", "not_started", "Resume / retry subtitles"),
    "waiting_for_post_live_captions": ("subtitles", "not_started", "Resume / retry subtitles"),
    "post_live_captions_not_visible_to_ytdlp": ("subtitles", "not_started", "Resume / retry subtitles"),
    "only_live_chat_or_subtitles_not_ready": ("subtitles", "not_started", "Resume / retry subtitles"),
    "parse_deferred": ("parsed", "downloaded", "Resume parse"),
    "segment_deferred": ("segmented", "parsed", "Resume segment"),
}

JOB_STATUSES = ("running", "success", "error", "skipped")

MAX_JOB_OUTPUT_CHARS = 48_000

ACTIVE_JOBS: set[int] = set()

WORKFLOW_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS workflow_jobs (
    job_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id    TEXT NOT NULL,
    step        TEXT NOT NULL,
    command     TEXT,
    status      TEXT NOT NULL,
    return_code INTEGER,
    stdout      TEXT,
    stderr      TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_jobs_video_id
ON workflow_jobs(video_id);
CREATE INDEX IF NOT EXISTS idx_workflow_jobs_status
ON workflow_jobs(status);
"""


def mark_stale_running_jobs(max_minutes: int = 30) -> int:
    """Mark long-running jobs as error. Returns count updated."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_minutes)).isoformat()
    finished = datetime.now(timezone.utc).isoformat()
    conn = connect_db()
    try:
        rows = conn.execute(
            """
            SELECT job_id FROM workflow_jobs
            WHERE status = 'running' AND started_at < ?
            """,
            (cutoff,),
        ).fetchall()
        for row in rows:
            conn.execute(
                """
                UPDATE workflow_jobs
                SET status = 'error',
                    return_code = -1,
                    finished_at = ?,
                    stderr = 'Marked as stale running job after timeout'
                WHERE job_id = ?
                """,
                (finished, row[0]),
            )
        if rows:
            conn.commit()
        return len(rows)
    finally:
        conn.close()


def ensure_workflow_jobs_table() -> None:
    conn = connect_db()
    try:
        conn.executescript(WORKFLOW_JOBS_DDL)
        conn.commit()
    finally:
        conn.close()
    mark_stale_running_jobs(30)


def _truncate(text: str | None) -> str | None:
    if text is None:
        return None
    if len(text) <= MAX_JOB_OUTPUT_CHARS:
        return text
    return text[: MAX_JOB_OUTPUT_CHARS - 40] + "\n… [truncated]"


def create_job(video_id: str, step: str, command: str) -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn = connect_db()
    try:
        cur = conn.execute(
            """
            INSERT INTO workflow_jobs (
                video_id, step, command, status, started_at, created_at
            ) VALUES (?, ?, ?, 'running', ?, ?)
            """,
            (video_id, step, command, now, now),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def finish_job(
    job_id: int,
    *,
    status: str,
    return_code: int | None,
    stdout: str | None,
    stderr: str | None,
) -> None:
    finished = datetime.now(timezone.utc).isoformat()
    conn = connect_db()
    try:
        conn.execute(
            """
            UPDATE workflow_jobs
            SET status = ?, return_code = ?, stdout = ?, stderr = ?, finished_at = ?
            WHERE job_id = ?
            """,
            (
                status,
                return_code,
                _truncate(stdout),
                _truncate(stderr),
                finished,
                job_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def get_running_job(video_id: str) -> dict[str, Any] | None:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT * FROM workflow_jobs
            WHERE video_id = ? AND status = 'running'
            ORDER BY job_id DESC LIMIT 1
            """,
            (video_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_running_discovery_job() -> dict[str, Any] | None:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT * FROM workflow_jobs
            WHERE video_id = ? AND step = ? AND status = 'running'
            ORDER BY job_id DESC LIMIT 1
            """,
            (GLOBAL_VIDEO_ID, DISCOVER_STEP),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_last_discovery_job() -> dict[str, Any] | None:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT * FROM workflow_jobs
            WHERE video_id = ? AND step = ?
            ORDER BY job_id DESC LIMIT 1
            """,
            (GLOBAL_VIDEO_ID, DISCOVER_STEP),
        ).fetchone()
        return enrich_job(dict(row)) if row else None
    finally:
        conn.close()


def get_last_job(video_id: str) -> dict[str, Any] | None:
    conn = connect_db()
    try:
        row = conn.execute(
            """
            SELECT * FROM workflow_jobs
            WHERE video_id = ?
            ORDER BY job_id DESC LIMIT 1
            """,
            (video_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def fetch_all_running_jobs() -> list[dict[str, Any]]:
    conn = connect_db()
    try:
        rows = conn.execute(
            "SELECT * FROM workflow_jobs WHERE status = 'running' ORDER BY job_id DESC"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def fetch_running_jobs_by_video() -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for row in fetch_all_running_jobs():
        vid = row.get("video_id")
        if vid and vid != GLOBAL_VIDEO_ID:
            result[vid] = row
    return result


def get_job_by_id(job_id: int) -> dict[str, Any] | None:
    conn = connect_db()
    try:
        row = conn.execute(
            "SELECT * FROM workflow_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return enrich_job(dict(row)) if row else None
    finally:
        conn.close()


def finished_job_message(job: dict[str, Any], label: str) -> tuple[str, str]:
    """Return (notify_type, message) for a completed job."""
    stdout = job.get("stdout") or ""
    stderr = job.get("stderr") or ""
    return_code = int(job.get("return_code") or 0)
    status = job.get("status") or "error"
    step = job.get("step")

    if step == DISCOVER_STEP:
        _, msg, _ = classify_discovery_result(return_code, stdout, stderr)
    else:
        _, msg, _ = classify_job_result(return_code, stdout, stderr)

    if status == "success":
        return "positive", msg or f"{label}: sukces"
    if status == "skipped":
        return "warning", msg or f"{label}: pominięto"
    return "negative", msg or f"{label}: błąd (exit {return_code})"


def fetch_last_jobs_by_video(video_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not video_ids:
        return {}
    placeholders = ",".join("?" * len(video_ids))
    conn = connect_db()
    try:
        rows = conn.execute(
            f"""
            SELECT w.* FROM workflow_jobs w
            INNER JOIN (
                SELECT video_id, MAX(job_id) AS max_job_id
                FROM workflow_jobs
                WHERE video_id IN ({placeholders})
                GROUP BY video_id
            ) t ON w.job_id = t.max_job_id
            """,
            video_ids,
        ).fetchall()
        return {row["video_id"]: enrich_job(dict(row)) for row in rows}
    finally:
        conn.close()


def parse_stdout_json(stdout: str) -> dict[str, Any] | None:
    if not stdout or not stdout.strip():
        return None
    text = stdout.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def download_summary_from_stdout(stdout: str) -> dict[str, Any]:
    payload = parse_stdout_json(stdout) or {}
    results = payload.get("results") or []
    first = results[0] if results else {}
    return {
        "selected_sub_lang": first.get("selected_sub_lang") or payload.get("selected_sub_lang"),
        "downloaded_files": first.get("downloaded_files") or payload.get("downloaded_files"),
        "transcript_path": first.get("transcript_path") or payload.get("transcript_path"),
        "skipped_existing": first.get("skipped_existing"),
    }


def enrich_job(job: dict[str, Any] | None) -> dict[str, Any] | None:
    if not job:
        return None
    enriched = dict(job)
    payload = parse_stdout_json(enriched.get("stdout") or "")
    if payload and payload.get("skip_reason"):
        enriched["skip_reason"] = payload["skip_reason"]
    if enriched.get("step") == "subtitles" or (
        payload and "selected_sub_lang" in payload
    ):
        enriched["download_summary"] = download_summary_from_stdout(
            enriched.get("stdout") or ""
        )
    if enriched.get("step") == "segmented" or (
        payload and "segments_created_count" in payload
    ):
        enriched["segment_summary"] = segment_summary_from_stdout(
            enriched.get("stdout") or ""
        )
    if enriched.get("step") == "claims" or (
        payload and "checked_segments_count" in payload
    ):
        enriched["claims_summary"] = claims_summary_from_stdout(
            enriched.get("stdout") or ""
        )
    return enriched


def classify_discovery_result(
    return_code: int,
    stdout: str,
    stderr: str,
) -> tuple[str, str | None, str | None]:
    """Return (status, user_message, skip_reason) for discover_youtube.py."""
    if return_code != 0:
        err = (stderr or stdout or "").strip().splitlines()
        tail = err[-1] if err else f"exit code {return_code}"
        return "error", f"Error: {tail[:300]}", None

    payload = parse_stdout_json(stdout)
    if payload and payload.get("error"):
        return "error", str(payload["error"]), None

    new_count = int(payload.get("new_videos_count") or 0) if payload else 0
    skipped = int(payload.get("skipped_existing_count") or 0) if payload else 0
    channels = int(payload.get("channels_checked") or 0) if payload else 0
    sources = int(payload.get("sources_checked") or 0) if payload else 0
    msg = (
        f"Dodano {new_count} nowych filmów, pominięto {skipped} istniejących "
        f"({channels} kanałów, {sources} źródeł)"
    )
    return "success", msg, None


def discovery_summary_from_stdout(stdout: str) -> dict[str, int]:
    payload = parse_stdout_json(stdout) or {}
    return {
        "new_videos_count": int(payload.get("new_videos_count") or 0),
        "skipped_existing_count": int(payload.get("skipped_existing_count") or 0),
        "channels_checked": int(payload.get("channels_checked") or 0),
        "sources_checked": int(payload.get("sources_checked") or 0),
    }


def classify_job_result(
    return_code: int,
    stdout: str,
    stderr: str,
) -> tuple[str, str | None, str | None]:
    """Return (status, user_message, skip_reason)."""
    if return_code != 0:
        err = (stderr or stdout or "").strip().splitlines()
        tail = err[-1] if err else f"exit code {return_code}"
        return "error", f"Error: {tail[:300]}", None

    payload = parse_stdout_json(stdout)
    skip_reason = None
    if payload:
        results = payload.get("results") or []
        if results:
            first = results[0]
            if first.get("transcript_status") in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
                msg = (
                    first.get("error_message")
                    or first.get("subtitle_diagnostic")
                    or LIVE_EVENT_DEFERRED_MESSAGE
                )
                sr = first.get("skip_reason") or "live_event_not_started"
                return "skipped", msg, sr
            if first.get("transcript_status") == "no_transcript":
                msg = first.get("subtitle_diagnostic") or "No subtitles available for this video."
                sr = first.get("skip_reason") or "no_requested_subtitles"
                return "skipped", msg, sr
        jaga_warning = payload.get("jaga_below_min_score_warning")
        if isinstance(jaga_warning, str) and jaga_warning.strip():
            return "skipped", jaga_warning.strip(), jaga_warning.strip()
        skip_reason = payload.get("skip_reason")
        if isinstance(skip_reason, str):
            skip_reason = skip_reason.strip() or None
        checked = payload.get("checked_videos_count")
        if checked is None:
            checked = payload.get("checked_segments_count")
        if checked == 0 or skip_reason:
            msg = f"Skipped: {skip_reason}" if skip_reason else "Skipped: no work performed"
            return "skipped", msg, skip_reason

    return "success", None, None


def is_gemini_configured() -> bool:
    return bool(os.environ.get(GEMINI_API_KEY_ENV, "").strip())


def gemini_step_blocked(step: str) -> str | None:
    """Return user message if Gemini step cannot run (never log the key)."""
    if step == "claims" and not is_gemini_configured():
        return GEMINI_MISSING_MESSAGE
    return None


def run_subprocess_and_finish_job(
    job_id: int,
    cmd: list[str],
    *,
    cwd: Path,
    timeout_seconds: int = 7200,
    step: str | None = None,
) -> dict[str, Any]:
    """Run subprocess and persist result. No UI — safe for asyncio.to_thread."""
    ACTIVE_JOBS.add(job_id)
    try:
        try:
            result = subprocess.run(
                cmd,
                cwd=str(cwd),
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            stdout = result.stdout or ""
            stderr = result.stderr or ""
            if step == DISCOVER_STEP:
                status, message, skip_reason = classify_discovery_result(
                    result.returncode, stdout, stderr
                )
            else:
                status, message, skip_reason = classify_job_result(
                    result.returncode, stdout, stderr
                )
            finish_job(
                job_id,
                status=status,
                return_code=result.returncode,
                stdout=stdout,
                stderr=stderr,
            )
            return {
                "status": status,
                "message": message,
                "skip_reason": skip_reason,
                "return_code": result.returncode,
            }
        except Exception:  # noqa: BLE001
            tb = traceback.format_exc()
            finish_job(
                job_id,
                status="error",
                return_code=-1,
                stdout="",
                stderr=tb,
            )
            return {
                "status": "error",
                "message": f"Error: {tb.splitlines()[-1][:300]}",
                "skip_reason": None,
                "return_code": -1,
            }
    finally:
        ACTIVE_JOBS.discard(job_id)


def script_args_for_step(
    video_id: str,
    step: str,
    *,
    force: bool = False,
) -> tuple[str, list[str]]:
    if step == "subtitles":
        args = ["download_subtitles.py", f"--video-id={video_id}"]
        if force:
            args.append("--force")
        return "Download subtitles", args
    if step == "parsed":
        return "Parse VTT", ["parse_vtt.py", f"--video-id={video_id}"]
    if step == "segmented":
        return "Fast segment", [
            "segment_transcript.py",
            f"--video-id={video_id}",
            "--only-matching-cues",
            "--match-window-seconds",
            "60",
            "--fast-cleanup",
            "--preview",
            "5",
        ]
    if step == "claims":
        return "Extract Gemini", [
            "extract_claims.py",
            f"--video-id={video_id}",
            "--limit",
            "10",
            "--provider",
            "gemini",
        ]
    raise ValueError(f"Unknown workflow step: {step}")


def is_transcript_deferred(transcript_status: str) -> bool:
    return transcript_status.endswith("_deferred") or transcript_status in DEFERRED_TRANSCRIPT_STATUSES


def is_workflow_paused(video: dict[str, Any]) -> bool:
    ts = video.get("transcript_status") or ""
    if is_transcript_deferred(ts):
        return True
    return int(video.get("deferred_claim_segments") or 0) > 0


def get_deferred_ui(video: dict[str, Any]) -> dict[str, Any] | None:
    """Return deferred banner info for card, if any."""
    ts = video.get("transcript_status") or ""
    if ts in DEFERRED_TRANSCRIPT_STATUSES:
        step, resume_status, label = DEFERRED_TRANSCRIPT_STATUSES[ts]
        descriptions = {
            "download_deferred": (
                "Transmisja zaplanowana — napisy będą dostępne po starcie "
                "lub zakończeniu live."
            ),
            "waiting_for_post_live_captions": "Oczekiwanie na napisy po zakończeniu transmisji.",
            "post_live_captions_not_visible_to_ytdlp": "Napisy po zakończeniu transmisji niewidoczne dla yt-dlp.",
            "only_live_chat_or_subtitles_not_ready": "Dostępny tylko czat live lub napisy niegotowe.",
            "parse_deferred": "Parsowanie VTT wstrzymane",
            "segment_deferred": "Segmentacja wstrzymana",
        }
        return {
            "kind": "transcript",
            "transcript_status": ts,
            "step": step,
            "resume_status": resume_status,
            "label": label,
            "description": descriptions.get(ts, "Workflow wstrzymany"),
        }
    if int(video.get("deferred_claim_segments") or 0) > 0:
        return {
            "kind": "claims",
            "step": "claims",
            "label": "Resume claims",
            "description": "Ekstrakcja claims wstrzymana",
        }
    return None


def resume_transcript_workflow(video_id: str, target_status: str) -> None:
    conn = connect_db()
    try:
        conn.execute(
            "UPDATE videos SET transcript_status = ? WHERE video_id = ?",
            (target_status, video_id),
        )
        conn.commit()
    finally:
        conn.close()


def resume_claims_workflow(video_id: str) -> int:
    conn = connect_db()
    try:
        cur = conn.execute(
            """
            UPDATE transcript_segments
            SET claims_status = 'pending'
            WHERE video_id = ? AND claims_status = 'deferred'
            """,
            (video_id,),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def format_dt_warsaw(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "—"
    text = str(value).strip().replace("Z", "+00:00")
    try:
        if text.replace(".", "", 1).isdigit() and len(text) <= 15:
            dt = datetime.fromtimestamp(float(text), tz=timezone.utc)
        elif len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
        else:
            dt = datetime.fromisoformat(text)
        
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
            
        dt_warsaw = dt.astimezone(ZoneInfo("Europe/Warsaw"))
        return dt_warsaw.strftime("%Y-%m-%d %H:%M %Z")
    except Exception:
        return text[:16] if len(text) >= 16 else text


def classify_video_state(video: dict[str, Any]) -> dict[str, str]:
    ts = video.get("transcript_status") or "not_started"
    live_status = video.get("live_status") or ""
    skip_reason = video.get("skip_reason") or ""
    claim_count = int(video.get("claim_count") or 0)
    jaga_segment_count = int(video.get("jaga_segment_count") or 0)
    pending_segments = int(video.get("pending_claim_segments") or 0)

    # 1. Upcoming
    if live_status == "upcoming" or (ts in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready") and skip_reason == "live_event_not_started"):
        start_str = format_dt_warsaw(video.get("scheduled_start"))
        return {
            "state": "upcoming_stream",
            "label": "Upcoming",
            "suggested_action": "Retry later",
            "description": f"Stream starts at {start_str}. Try after it ends."
        }
    
    # 1.5 Ended Live checks (must run before live now)
    if ts not in ("downloaded", "parsed", "segmented") and claim_count == 0:
        if live_status in ("was_live", "post_live") or skip_reason in (
            "post_live_only_live_chat",
            "post_live_subtitles_unavailable",
            "post_live_captions_not_visible_to_ytdlp",
            "only_live_chat_or_subtitles_not_ready"
        ) or ts in (
            "waiting_for_post_live_captions",
            "post_live_captions_not_visible_to_ytdlp",
            "only_live_chat_or_subtitles_not_ready"
        ):
            diag = video.get("subtitle_diagnostic") or ""
            if skip_reason == "post_live_only_live_chat":
                desc = diag or "Stream has ended. Only live chat is available (no downloadable captions/subtitles)."
                if "currently live" in desc.lower() or "program is currently live" in desc.lower():
                    desc = "Stream has ended. Only live chat is available (no downloadable captions/subtitles)."
                return {
                    "state": "post_live_only_live_chat",
                    "label": "Only live chat available",
                    "suggested_action": "Retry later",
                    "description": desc
                }
            elif skip_reason == "post_live_captions_not_visible_to_ytdlp" or ts == "post_live_captions_not_visible_to_ytdlp":
                desc = diag or "Stream has ended, but captions not visible to yt-dlp."
                if "currently live" in desc.lower() or "program is currently live" in desc.lower():
                    desc = "Stream has ended, but captions not visible to yt-dlp."
                return {
                    "state": "post_live_captions_not_visible_to_ytdlp",
                    "label": "Ended live — captions not visible to yt-dlp",
                    "suggested_action": "Retry later",
                    "description": desc
                }
            elif skip_reason == "post_live_subtitles_unavailable" or "Stream has ended" in diag:
                desc = diag or "Stream has ended, but yt-dlp does not currently see captions/subtitles."
                if "currently live" in desc.lower() or "program is currently live" in desc.lower():
                    desc = "Stream has ended, but yt-dlp does not currently see captions/subtitles."
                return {
                    "state": "post_live_subtitles_unavailable",
                    "label": "Ended live — captions unavailable",
                    "suggested_action": "Retry later",
                    "description": desc
                }
            else:
                desc = diag or "Stream recently ended. Subtitles may appear later."
                if "currently live" in desc.lower() or "program is currently live" in desc.lower():
                    desc = "Stream recently ended. Subtitles may appear later."
                return {
                    "state": "recently_ended_waiting_for_captions",
                    "label": "Waiting for post-live captions",
                    "suggested_action": "Retry later",
                    "description": desc
                }

    # 2. Live now
    if live_status == "live" or live_status == "is_live" or (ts in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready") and skip_reason == "only_live_chat_or_subtitles_not_ready"):
        return {
            "state": "live_now",
            "label": "Live now",
            "suggested_action": "Retry later",
            "description": "Program is currently live. Captions/transcript may be unavailable until after the stream ends."
        }
    
    # 3. Recently ended / waiting for captions fallback
    if live_status in ("was_live", "post_live") and ts not in ("downloaded", "parsed", "segmented"):
        return {
            "state": "recently_ended_waiting_for_captions",
            "label": "Waiting for post-live captions",
            "suggested_action": "Retry later",
            "description": "Stream recently ended. Subtitles may appear later."
        }

    # 6. Claims ready
    if claim_count > 0:
        return {
            "state": "claims_ready",
            "label": "Claims ready",
            "suggested_action": "Show claims",
            "description": "Claims already generated"
        }

    # 7. Segments ready
    if ts == "segmented":
        if jaga_segment_count > 0:
            return {
                "state": "segments_ready",
                "label": "Ready for claims",
                "suggested_action": "Generate claims",
                "description": f"Jaga segments: {jaga_segment_count} → ready for claims"
            }
        else:
            return {
                "state": "segments_ready",
                "label": "No Jaga hits",
                "suggested_action": "Show claims",
                "description": "No Jaga-relevant segments found"
            }

    # 8. Transcript ready (parsed)
    if ts == "parsed":
        return {
            "state": "transcript_ready",
            "label": "Ready for segmentation",
            "suggested_action": "Run segmentation",
            "description": "Transcript ready for segmentation"
        }

    # 9. Subtitles available (downloaded but not parsed)
    if ts == "downloaded":
        return {
            "state": "subtitles_available",
            "label": "Ready for parsing",
            "suggested_action": "Run parse",
            "description": "Subtitles downloaded, ready for parsing"
        }

    # 10. Default / Ready for pipeline
    return {
        "state": "ready_for_pipeline",
        "label": "Ready",
        "suggested_action": "Run subtitles",
        "description": "Ready to process"
    }


def determine_next_step(video: dict[str, Any]) -> tuple[str | None, list[str] | None, str | None]:
    """Return (step_key, script_args, info_message) for Run next step."""
    state_info = classify_video_state(video)
    state = state_info["state"]
    
    if state in ("upcoming_stream", "live_now"):
        return None, None, state_info["description"]
        
    if is_workflow_paused(video):
        return None, None, "Workflow paused — use Resume before Run next step."

    ts = video.get("transcript_status") or "not_started"
    vid = video["video_id"]
    pending = int(video.get("pending_claim_segments") or 0)
    claim_count = int(video.get("claim_count") or 0)

    if ts in ("not_started", "error", "download_error", "no_transcript"):
        _, args = script_args_for_step(vid, "subtitles")
        return "subtitles", args, None

    if ts in ("downloaded", "parse_error"):
        _, args = script_args_for_step(vid, "parsed")
        return "parsed", args, None

    if ts in ("parsed", "segment_error"):
        _, args = script_args_for_step(vid, "segmented")
        return "segmented", args, None

    if ts == "segmented" and pending > 0:
        _, args = script_args_for_step(vid, "claims")
        return "claims", args, None

    if claim_count > 0 and pending == 0:
        return None, None, "Workflow already complete. Use Show claims."

    if ts == "segmented":
        return None, None, "No pending Jaga-related segments. Use Show claims or advanced buttons."

    if ts in ("downloaded", "parsed", "segmented"):
        return None, None, f"Fix or retry step (transcript_status={ts!r})."

    return None, None, f"No automatic next step for transcript_status={ts!r}."


def human_skip_for_manual(step: str, video: dict[str, Any]) -> str | None:
    if is_workflow_paused(video):
        return "Workflow paused — use Resume first."
    ts = video.get("transcript_status") or "not_started"
    if step == "parsed" and ts == "not_started":
        return "Skipped: video is not downloaded yet."
    if step == "segmented" and ts not in ("parsed", "segmented", "segment_error"):
        return "Skipped: video is not parsed yet."
    if step == "claims":
        pending = int(video.get("pending_claim_segments") or 0)
        if pending == 0:
            return "Skipped: no pending Jaga-related segments."
    return None


def compute_step_statuses(
    video: dict[str, Any],
    running_step: str | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    ts = video.get("transcript_status") or "not_started"
    segment_count = int(video.get("segment_count") or 0)
    jaga_segment_count = int(video.get("jaga_segment_count") or 0)
    claim_count = int(video.get("claim_count") or 0)
    pending = int(video.get("pending_claim_segments") or 0)
    claim_errors = int(video.get("claim_error_segments") or 0)
    deferred_claims = int(video.get("deferred_claim_segments") or 0)
    step_labels: dict[str, str] = {}

    statuses: dict[str, str] = {}

    def wrap(step: str, base: str) -> str:
        if running_step == step:
            return "running"
        return base

    statuses["discovery"] = wrap("discovery", "done")

    if running_step == "subtitles":
        sub = "running"
    elif ts in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
        sub = "deferred"
    elif ts in ("downloaded", "parsed", "segmented"):
        sub = "done"
    elif ts in ("error", "download_error", "no_transcript"):
        sub = "error"
    elif ts == "not_started":
        sub = "pending"
    else:
        sub = "pending"
    statuses["subtitles"] = sub

    if running_step == "parsed":
        parsed = "running"
    elif ts == "parse_deferred":
        parsed = "deferred"
    elif ts in ("parsed", "segmented"):
        parsed = "done"
    elif ts == "parse_error":
        parsed = "error"
    elif ts == "downloaded":
        parsed = "pending"
    else:
        parsed = "pending"
    statuses["parsed"] = parsed

    if running_step == "segmented":
        seg = "running"
    elif ts == "segment_deferred":
        seg = "deferred"
    elif ts == "segmented" and segment_count == 0:
        seg = "no_hits"
        step_labels["segmented"] = "Brak trafień"
    elif (ts == "segmented" or segment_count > 0) and segment_count > 0 and jaga_segment_count == 0:
        seg = "no_jaga"
        step_labels["segmented"] = "Brak Jaga"
    elif ts == "segmented" or segment_count > 0:
        seg = "done"
        step_labels["segmented"] = "Segment OK"
    elif ts == "segment_error":
        seg = "error"
    elif ts == "parsed":
        seg = "pending"
    else:
        seg = "pending"
    statuses["segmented"] = seg

    if running_step == "claims":
        cl = "running"
    elif claim_errors > 0:
        cl = "error"
    elif claim_count > 0 and pending == 0 and deferred_claims == 0:
        cl = "done"
    elif deferred_claims > 0 and pending == 0:
        cl = "deferred"
    elif pending > 0:
        cl = "pending"
    else:
        cl = "pending"
    statuses["claims"] = cl

    return statuses, step_labels


STEP_ICONS = {
    "done": "✅",
    "pending": "⬜",
    "running": "⏳",
    "error": "❌",
    "skipped": "⏭",
    "deferred": "⏸",
    "no_hits": "⚠",
    "no_jaga": "⚠",
}

STEP_CSS = {
    "done": "jd-wf-done",
    "pending": "jd-wf-pending",
    "running": "jd-wf-running",
    "error": "jd-wf-error",
    "skipped": "jd-wf-skipped",
    "deferred": "jd-wf-deferred",
    "no_hits": "jd-wf-skipped",
    "no_jaga": "jd-wf-skipped",
}


DEBUG_TRANSCRIPT_TERMS = (
    "jagiell",
    "jaga",
    "masłow",
    "maslow",
    "białyst",
    "bialyst",
    "dyrektor sportowy",
    "transfer",
    "siemieniec",
    "płatek",
    "platek",
)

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


def fold_text_for_search(text: str) -> str:
    return (text or "").lower().translate(_POLISH_FOLD)


def _debug_term_matches(term: str, text: str) -> bool:
    folded_text = fold_text_for_search(text)
    folded_term = fold_text_for_search(term.strip())
    if not folded_term:
        return False
    if len(folded_term) >= 4:
        return folded_term in folded_text
    pattern = r"(?<!\w)" + re.escape(folded_term) + r"(?!\w)"
    return re.search(pattern, folded_text) is not None


def search_transcript_cues_by_terms(
    video_id: str,
    terms: tuple[str, ...] | list[str] | None = None,
    *,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Search raw transcript_cues for debug terms (no Gemini, read-only)."""
    from term_disambiguation import debug_term_match

    search_terms = list(terms or DEBUG_TRANSCRIPT_TERMS)
    conn = connect_db()
    try:
        rows = conn.execute(
            """
            SELECT cue_id, start_time, end_time, start_seconds, end_seconds, text
            FROM transcript_cues
            WHERE video_id = ?
            ORDER BY start_seconds ASC, cue_id ASC
            """,
            (video_id,),
        ).fetchall()
    finally:
        conn.close()

    hits: list[dict[str, Any]] = []
    for row in rows:
        cue = dict(row)
        text = cue.get("text") or ""
        matched: list[str] = []
        warnings: list[str] = []
        for t in search_terms:
            ok, warning = debug_term_match(t, text)
            if not ok:
                continue
            matched.append(t)
            if warning and warning not in warnings:
                warnings.append(warning)
        if not matched:
            continue
        hits.append({**cue, "matched_terms": matched, "match_warnings": warnings})
        if len(hits) >= limit:
            break
    return hits


def youtube_timestamp_url(url: str, start_seconds: float) -> str:
    base = (url or "").strip()
    if not base:
        return ""
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}t={int(start_seconds)}"


def claims_summary_from_stdout(stdout: str) -> dict[str, Any]:
    payload = parse_stdout_json(stdout) or {}
    return {
        "checked_segments_count": payload.get("checked_segments_count"),
        "claims_created_count": payload.get("claims_created_count"),
        "min_score": payload.get("min_score"),
        "min_score_applied": payload.get("min_score_applied"),
        "pending_jaga_segments_total": payload.get("pending_jaga_segments_total"),
        "pending_jaga_segments_above_min_score": payload.get(
            "pending_jaga_segments_above_min_score"
        ),
        "jaga_below_min_score_warning": payload.get("jaga_below_min_score_warning"),
    }


def segment_summary_from_stdout(stdout: str) -> dict[str, Any]:
    payload = parse_stdout_json(stdout) or {}
    if not payload:
        return {}
    summary: dict[str, Any] = {
        "matching_mode": payload.get("matching_mode"),
        "hit_cue_count": payload.get("hit_cue_count"),
        "merged_windows": payload.get("merged_windows"),
        "segments_created_count": payload.get("segments_created_count"),
        "jaga_related_segments_count": payload.get("jaga_related_segments_count"),
        "segment_warning": payload.get("segment_warning"),
    }
    results = payload.get("results") or []
    if results:
        first = results[0]
        if summary["hit_cue_count"] is None:
            summary["hit_cue_count"] = first.get("match_hits")
        if summary["merged_windows"] is None:
            summary["merged_windows"] = first.get("match_windows")
        if summary["segments_created_count"] is None:
            summary["segments_created_count"] = first.get("segments_created")
        if summary["jaga_related_segments_count"] is None:
            summary["jaga_related_segments_count"] = first.get("jaga_related_segments")
        if summary["matching_mode"] is None:
            summary["matching_mode"] = first.get("matching_mode")
    hit_count = int(summary.get("hit_cue_count") or 0)
    if hit_count == 0 and summary.get("matching_mode") == "only_matching_cues":
        summary["segment_warning"] = (
            "No watch-term hits in subtitles. Try full segment or manual around-time segment."
        )
    return summary


def is_upcoming_or_live(video: dict[str, Any]) -> bool:
    """Check if the video is currently upcoming, live, or recently ended waiting for subtitles."""
    from datetime import datetime, timezone
    
    live_status = video.get("live_status") or ""
    scheduled_start = video.get("scheduled_start") or ""
    ts = video.get("transcript_status") or "not_started"
    skip_reason = video.get("skip_reason") or ""
    
    # 1. live_status is upcoming
    if live_status == "upcoming":
        return True
        
    # 2. scheduled_start is in the future
    if scheduled_start:
        try:
            val = scheduled_start.replace("Z", "+00:00") if "Z" in scheduled_start else scheduled_start
            dt = datetime.fromisoformat(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt > datetime.now(timezone.utc):
                return True
        except Exception:
            pass
            
    # 3. live_status is live (and subtitles not ready yet)
    if live_status in ("live", "is_live"):
        if ts not in ("downloaded", "parsed", "segmented"):
            return True
            
    # 4. download_deferred due to live event not started or live chat
    if ts in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready") and skip_reason in ("live_event_not_started", "only_live_chat_or_subtitles_not_ready"):
        return True
        
    # 5. skipped due to live chat or subtitles not ready (and subtitles not ready yet)
    if skip_reason == "only_live_chat_or_subtitles_not_ready":
        if ts not in ("downloaded", "parsed", "segmented"):
            return True
            
    # 6. recently ended (was_live, post_live) and subtitles not ready yet
    if live_status in ("was_live", "post_live"):
        if ts not in ("downloaded", "parsed", "segmented"):
            return True
            
    return False
