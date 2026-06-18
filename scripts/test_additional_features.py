#!/usr/bin/env python3
"""Additional unit tests for usability improvements in Jaga Desk."""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPTS_DIR.parent

sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(ROOT_DIR / "apps"))

from term_disambiguation import score_jaga_segment
from extract_claims import deduplicate_claims, normalize_claim
from video_workflow import format_dt_warsaw, classify_video_state, ACTIVE_JOBS
from jaga_desk import is_job_stale


def test_warsaw_time_formatting() -> None:
    # Test summer time (CEST / UTC+2)
    dt_summer = "2026-06-18T00:00:00Z"
    formatted_summer = format_dt_warsaw(dt_summer)
    assert "2026-06-18 02:00" in formatted_summer, f"Expected 02:00, got: {formatted_summer}"
    assert "CEST" in formatted_summer, f"Expected CEST, got: {formatted_summer}"

    # Test winter time (CET / UTC+1)
    dt_winter = "2026-12-18T00:00:00Z"
    formatted_winter = format_dt_warsaw(dt_winter)
    assert "2026-12-18 01:00" in formatted_winter, f"Expected 01:00, got: {formatted_winter}"
    assert "CET" in formatted_winter, f"Expected CET, got: {formatted_winter}"

    # Test timestamp
    ts_summer = 1781740800  # 2026-06-18 00:00:00 UTC
    formatted_ts = format_dt_warsaw(ts_summer)
    assert "2026-06-18 02:00" in formatted_ts, f"Expected 02:00, got: {formatted_ts}"
    assert "CEST" in formatted_ts, f"Expected CEST, got: {formatted_ts}"


def test_generic_terms_downranking() -> None:
    # A segment containing only generic transfer terms should not be classified as Jaga-related
    text_generic = "Szykuje się duży transfer w Ekstraklasie. Nowy dyrektor sportowy i cały pion transferowy analizują rynek pod kątem okna transferowego."
    watch_terms = ["transfer", "pion transferowy", "okno transferowe", "dyrektor sportowy"]
    is_jaga, matched_info, relevance = score_jaga_segment(text_generic, watch_terms)
    
    assert is_jaga == 0, f"Expected is_jaga=0 for generic terms, got {is_jaga}"
    assert "transfer" in matched_info["weak"]
    assert len(matched_info["strong"]) == 0

    # Combining generic terms with a strong term should make the segment Jaga-related
    text_jaga = "Jagiellonia Białystok planuje duży transfer w tym oknie transferowym."
    is_jaga_2, matched_info_2, relevance_2 = score_jaga_segment(text_jaga, watch_terms + ["Jagiellonia"])
    assert is_jaga_2 == 1, f"Expected is_jaga=1, got {is_jaga_2}"
    assert "Jagiellonia" in matched_info_2["strong"]
    assert "transfer" in matched_info_2["weak"]

    # Combining generic terms with a person term should also make it Jaga-related
    text_person = "Dyrektor sportowy Masłowski pilotuje ten transfer."
    is_jaga_3, matched_info_3, relevance_3 = score_jaga_segment(text_person, watch_terms + ["Masłowski"])
    assert is_jaga_3 == 1, f"Expected is_jaga=1, got {is_jaga_3}"
    assert "Masłowski" in matched_info_3["strong"]
    assert "transfer" in matched_info_3["weak"]


def test_max_claims_limit_and_deduplication() -> None:
    # 1. Test max 2 claims hard limit
    claims_list = [
        {
            "claim": "Claim A: Jagiellonia has a new transfer target.",
            "quote": "Jagiellonia Białystok rozmawia z nowym napastnikiem.",
            "importance_score": 8,
            "confidence": "high",
        },
        {
            "claim": "Claim B: Siemieniec comments on tactical adjustments.",
            "quote": "Adrian Siemieniec tłumaczy ustawienie zespołu w ostatnim meczu.",
            "importance_score": 6,
            "confidence": "medium",
        },
        {
            "claim": "Claim C: Masłowski is working on departures.",
            "quote": "Łukasz Masłowski wspomina o odejściach zawodników z Białegostoku.",
            "importance_score": 5,
            "confidence": "low",
        }
    ]
    normalized = [normalize_claim(c) for c in claims_list]
    deduped = deduplicate_claims(normalized)
    
    assert len(deduped) <= 2, f"Expected at most 2 claims, got {len(deduped)}"
    # Higher priority ones (A and B) should be kept
    claims_kept = [c["claim"] for c in deduped]
    assert any("Claim A" in c for c in claims_kept)
    assert any("Claim B" in c for c in claims_kept)
    assert not any("Claim C" in c for c in claims_kept)

    # 2. Test similarity deduplication (Jaccard similarity on claim text)
    similar_claims = [
        {
            "claim": "Jagiellonia Białystok planuje transfer nowego napastnika.",
            "quote": "Rozmawiamy z napastnikiem.",
            "importance_score": 6,
            "confidence": "high",
        },
        {
            "claim": "Nowy napastnik ma trafić do Jagiellonii Białystok.",
            "quote": "Rozmawiamy z napastnikiem.",
            "importance_score": 5,
            "confidence": "medium",
        }
    ]
    normalized_similar = [normalize_claim(c) for c in similar_claims]
    deduped_similar = deduplicate_claims(normalized_similar)
    assert len(deduped_similar) == 1, f"Expected 1 claim after deduplicating similar ones, got {len(deduped_similar)}"


def test_video_state_classification() -> None:
    # 1. Upcoming stream
    video_upcoming = {
        "video_id": "up1",
        "live_status": "upcoming",
        "scheduled_start": "2026-06-18T18:00:00Z",
        "transcript_status": "not_started",
    }
    state_upcoming = classify_video_state(video_upcoming)
    assert state_upcoming["state"] == "upcoming_stream"
    assert state_upcoming["label"] == "Upcoming"
    assert state_upcoming["suggested_action"] == "Retry later"
    assert "Stream starts at" in state_upcoming["description"]

    # 2. Live stream
    video_live = {
        "video_id": "live1",
        "live_status": "live",
        "transcript_status": "not_started",
    }
    state_live = classify_video_state(video_live)
    assert state_live["state"] == "live_now"
    assert state_live["label"] == "Live now"
    assert "Program is currently live" in state_live["description"]

    # 3. Claims ready
    video_done = {
        "video_id": "done1",
        "transcript_status": "segmented",
        "claim_count": 3,
    }
    state_done = classify_video_state(video_done)
    assert state_done["state"] == "claims_ready"
    assert state_done["label"] == "Claims ready"
    assert state_done["suggested_action"] == "Show claims"

    # 4. was_live + no subtitles -> not classified as "Live now", label "Ended live — captions not visible to yt-dlp", diagnostic mentions ended stream
    video_was_live_no_subs = {
        "video_id": "was_live_no_subs",
        "live_status": "was_live",
        "transcript_status": "download_deferred",
        "skip_reason": "post_live_captions_not_visible_to_ytdlp",
        "subtitle_diagnostic": "Stream has ended, but yt-dlp does not currently see captions/subtitles. YouTube may still be processing captions, or a PO token/newer yt-dlp may be required.",
    }
    state_was_live_no_subs = classify_video_state(video_was_live_no_subs)
    assert state_was_live_no_subs["state"] == "post_live_captions_not_visible_to_ytdlp"
    assert state_was_live_no_subs["label"] == "Ended live — captions not visible to yt-dlp"
    assert "currently live" not in state_was_live_no_subs["description"]
    assert "Stream has ended" in state_was_live_no_subs["description"]

    # 5. was_live + only live_chat -> classified correctly, diagnostic says only live chat available
    video_was_live_only_chat = {
        "video_id": "was_live_only_chat",
        "live_status": "was_live",
        "transcript_status": "download_deferred",
        "skip_reason": "post_live_only_live_chat",
        "subtitle_diagnostic": "Stream has ended. Only live chat is available (no downloadable captions/subtitles).",
    }
    state_was_live_only_chat = classify_video_state(video_was_live_only_chat)
    assert state_was_live_only_chat["state"] == "post_live_only_live_chat"
    assert state_was_live_only_chat["label"] == "Only live chat available"
    assert "Only live chat" in state_was_live_only_chat["description"]


def test_stale_job_detection() -> None:
    from datetime import datetime, timezone, timedelta
    # 1. Job not running -> not stale
    job_finished = {
        "job_id": 999,
        "status": "success",
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    assert not is_job_stale(job_finished)

    # 2. Job running and in ACTIVE_JOBS -> not stale
    job_active = {
        "job_id": 888,
        "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    ACTIVE_JOBS.add(888)
    assert not is_job_stale(job_active)
    ACTIVE_JOBS.discard(888)

    # 3. Job running, not in ACTIVE_JOBS, but very new (< 15 seconds) -> not stale
    job_new = {
        "job_id": 777,
        "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    assert not is_job_stale(job_new)

    # 4. Job running, not in ACTIVE_JOBS, and old (> 15 seconds) -> stale
    old_time = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()
    job_old = {
        "job_id": 666,
        "status": "running",
        "started_at": old_time,
    }
    assert is_job_stale(job_old)


def test_dash_prefixed_video_id_command() -> None:
    from video_workflow import script_args_for_step
    video_id = "-a7AEGQdPUs"
    
    for step in ("subtitles", "parsed", "segmented", "claims"):
        label, args = script_args_for_step(video_id, step)
        assert f"--video-id={video_id}" in args, f"Expected --video-id={video_id} in {args} for step {step}"
        assert "--video-id" not in args, f"Found separate --video-id argument in {args} for step {step}"
        assert video_id not in args, f"Found separate {video_id} argument in {args} for step {step}"


def test_upcoming_video_filtering() -> None:
    from video_workflow import is_upcoming_or_live
    from jaga_desk import fetch_videos
    from common import create_test_database
    import sqlite3
    from datetime import datetime, timezone, timedelta
    
    # 1. Test is_upcoming_or_live classification
    normal_vid = {"video_id": "normal", "live_status": "none", "transcript_status": "not_started"}
    assert not is_upcoming_or_live(normal_vid)
    
    upcoming_vid = {"video_id": "upcoming", "live_status": "upcoming", "transcript_status": "not_started"}
    assert is_upcoming_or_live(upcoming_vid)
    
    future_time = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    future_vid = {"video_id": "future", "scheduled_start": future_time, "transcript_status": "not_started"}
    assert is_upcoming_or_live(future_vid)
    
    live_vid = {"video_id": "live", "live_status": "live", "transcript_status": "not_started"}
    assert is_upcoming_or_live(live_vid)
    
    processed_live_vid = {"video_id": "live_proc", "live_status": "live", "transcript_status": "segmented"}
    assert not is_upcoming_or_live(processed_live_vid)
    
    # 2. Test database filtering inside fetch_videos
    test_db = create_test_database()
    conn = sqlite3.connect(test_db)
    
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO channels(id, name, url) VALUES ('ch1', 'Kanał', 'https://youtube')"
    )
    for v in [
        ("v_normal", "Normal Video Title", "none", None, "not_started"),
        ("v_upcoming", "Upcoming stream", "upcoming", None, "not_started"),
        ("v_future", "Future scheduled start", "none", future_time, "not_started"),
        ("v_live", "Live right now", "live", None, "not_started"),
    ]:
        conn.execute(
            """
            INSERT INTO videos(
                video_id, title, channel_id, channel_name, source_kind, status,
                transcript_status, live_status, scheduled_start, discovered_at
            ) VALUES (?, ?, 'ch1', 'Kanał', 'youtube', 'discovered', ?, ?, ?, ?)
            """,
            (v[0], v[1], v[4], v[2], v[3], now)
        )
    conn.commit()
    conn.close()
    
    import jaga_desk
    import common
    orig_resolve = common.resolve_db_path
    common.resolve_db_path = lambda: test_db
    
    try:
        res_default = fetch_videos(
            channel="all", source_kind="all", transcript_status="all",
            video_status="all", workflow_state="all", search="",
            only_jaga=False, only_claims=False, published_after="",
            published_before="", added_today=False, show_upcoming_live=False
        )
        assert len(res_default) == 1, f"Expected 1 video, got {len(res_default)}: {[x['video_id'] for x in res_default]}"
        assert res_default[0]["video_id"] == "v_normal"
        
        res_all = fetch_videos(
            channel="all", source_kind="all", transcript_status="all",
            video_status="all", workflow_state="all", search="",
            only_jaga=False, only_claims=False, published_after="",
            published_before="", added_today=False, show_upcoming_live=True
        )
        assert len(res_all) == 4, f"Expected 4 videos, got {len(res_all)}"
        
        res_search = fetch_videos(
            channel="all", source_kind="all", transcript_status="all",
            video_status="all", workflow_state="all", search="Upcoming",
            only_jaga=False, only_claims=False, published_after="",
            published_before="", added_today=False, show_upcoming_live=False
        )
        assert len(res_search) == 1
        assert res_search[0]["video_id"] == "v_upcoming"
    finally:
        common.resolve_db_path = orig_resolve
        try:
            test_db.unlink()
        except OSError:
            pass


def test_retry_and_resume_features() -> None:
    from video_workflow import DEFERRED_TRANSCRIPT_STATUSES, get_deferred_ui, is_workflow_paused, script_args_for_step, classify_video_state, determine_next_step
    
    # 1. Test deferred statuses map to retry/resume action
    for status in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
        assert status in DEFERRED_TRANSCRIPT_STATUSES
        step, resume_status, label = DEFERRED_TRANSCRIPT_STATUSES[status]
        assert step == "subtitles"
        assert resume_status == "not_started"
        assert "Resume / retry" in label or "retry" in label.lower() or "Retry" in label

    # 2. Test get_deferred_ui returns the expected structure for them
    for status in ("download_deferred", "waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
        vid = {"video_id": "test1", "transcript_status": status}
        ui_info = get_deferred_ui(vid)
        assert ui_info is not None
        assert ui_info["kind"] == "transcript"
        assert ui_info["transcript_status"] == status
        assert ui_info["step"] == "subtitles"
        assert "Resume / retry" in ui_info["label"] or "retry" in ui_info["label"].lower() or "Retry" in ui_info["label"]

    # 3. Test retry command uses equal-style --video-id=<id> and --force
    label, args = script_args_for_step("some-id", "subtitles", force=True)
    assert args == ["download_subtitles.py", "--video-id=some-id", "--force"]

    # 4. Test was_live/deferred card does not show "Program is currently live" in description
    for status in ("waiting_for_post_live_captions", "post_live_captions_not_visible_to_ytdlp", "only_live_chat_or_subtitles_not_ready"):
        video_was_live = {
            "video_id": "was_live_test",
            "live_status": "was_live",
            "transcript_status": status,
            "skip_reason": status,
            "subtitle_diagnostic": "Program is currently live. Captions/transcript may be unavailable until after the stream ends.",
        }
        state_info = classify_video_state(video_was_live)
        assert "currently live" not in state_info["description"]
        assert "Stream recently ended" in state_info["description"] or "Stream has ended" in state_info["description"]

    # 5. After retry finishes (status becomes downloaded), next step is parsed
    video_retried = {
        "video_id": "retried_ok",
        "transcript_status": "downloaded",
    }
    step_key, args, info = determine_next_step(video_retried)
    assert step_key == "parsed"
    assert args == ["parse_vtt.py", "--video-id=retried_ok"]


def main() -> int:
    test_warsaw_time_formatting()
    test_generic_terms_downranking()
    test_max_claims_limit_and_deduplication()
    test_video_state_classification()
    test_stale_job_detection()
    test_dash_prefixed_video_id_command()
    test_upcoming_video_filtering()
    test_retry_and_resume_features()
    print("ALL usability tests passed successfully!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
