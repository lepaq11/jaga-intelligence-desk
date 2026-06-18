#!/usr/bin/env python3
"""Unit tests for download_subtitles missing-VTT classification."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from download_subtitles import (  # noqa: E402
    SKIP_REASON_DEFERRED_SUBS,
    SKIP_REASON_LIVE_EVENT,
    SKIP_REASON_NO_SUBTITLES,
    classify_missing_vtt,
    has_no_subtitle_indicators,
    only_live_chat_available,
    build_yt_dlp_cmd,
    build_yt_dlp_metadata_cmd,
)


def test_has_no_subtitle_indicators() -> None:
    out = "ERROR: has no automatic captions"
    assert has_no_subtitle_indicators(out)
    out2 = "There are no subtitles for the requested languages"
    assert has_no_subtitle_indicators(out2)
    out3 = "Available subtitles for VIDEO:\nEnglish - live_chat json"
    assert has_no_subtitle_indicators(out3)


def test_only_live_chat() -> None:
    out = "Available subtitles for abc:\nEnglish - live_chat json"
    assert only_live_chat_available(out)
    out2 = "Available subtitles for abc:\nPolish - vtt\nEnglish - live_chat json"
    assert not only_live_chat_available(out2)


def test_classify_no_transcript_for_old_video() -> None:
    video = {"title": "Old interview", "url": "https://youtu.be/x", "source_kind": "videos"}
    out = "There are no subtitles for the requested languages"
    status, reason, diag = classify_missing_vtt(video, out)
    assert status == "no_transcript"
    assert reason == SKIP_REASON_NO_SUBTITLES
    assert diag


def test_classify_deferred_for_live_chat() -> None:
    video = {"title": "Match live", "url": "https://youtu.be/x", "source_kind": "streams"}
    out = "Available subtitles:\nEnglish - live_chat json"
    status, reason, diag = classify_missing_vtt(video, out)
    assert status == "download_deferred"
    assert reason == SKIP_REASON_DEFERRED_SUBS
    assert diag


def test_classify_live_event() -> None:
    video = {"title": "Upcoming", "source_kind": "videos"}
    out = "This live event will begin in 2 hours"
    status, reason, _ = classify_missing_vtt(video, out)
    assert status == "download_deferred"
    assert reason == SKIP_REASON_LIVE_EVENT


def test_build_commands() -> None:
    cmd_meta, _ = build_yt_dlp_metadata_cmd("https://youtube.com/watch?v=123")
    assert "--dump-json" in cmd_meta
    assert "--write-subs" not in cmd_meta

    cmd_download, _ = build_yt_dlp_cmd("https://youtube.com/watch?v=123")
    assert "--dump-json" not in cmd_download
    assert "--write-subs" in cmd_download


def test_classify_using_metadata() -> None:
    video = {"title": "Testing metadata", "source_kind": "videos"}
    # 1. Upcoming
    status, reason, diag = classify_missing_vtt(video, "", {"live_status": "upcoming", "release_timestamp": 1781740800})
    assert status == "download_deferred"
    assert reason == SKIP_REASON_LIVE_EVENT
    assert "02:00" in diag # Warsaw time check

    # 2. Live
    status, reason, diag = classify_missing_vtt(video, "", {"live_status": "live"})
    assert status == "download_deferred"
    assert reason == SKIP_REASON_DEFERRED_SUBS
    assert "live" in diag.lower()


def test_process_video_flow_mocked() -> None:
    import download_subtitles
    calls = []
    
    def mock_run_metadata(url):
        calls.append(("metadata", url))
        class MockCompletedProcess:
            returncode = 0
            stdout = '{"live_status": "none"}'
            stderr = ""
        return MockCompletedProcess(), {"cookies_used": False}
        
    def mock_run_subs(url):
        calls.append(("subs", url))
        class MockCompletedProcess:
            returncode = 0
            stdout = ""
            stderr = ""
        return MockCompletedProcess(), {"cookies_used": False}

    orig_meta = download_subtitles.run_yt_dlp_metadata
    orig_subs = download_subtitles.run_yt_dlp_subs
    try:
        download_subtitles.run_yt_dlp_metadata = mock_run_metadata
        download_subtitles.run_yt_dlp_subs = mock_run_subs
        
        class MockConn:
            def commit(self):
                pass
            def execute(self, *args, **kwargs):
                pass
        
        # Test normal video
        video = {"video_id": "test_normal", "url": "https://youtube.com/watch?v=normal", "transcript_status": "not_started"}
        res = download_subtitles.process_video(MockConn(), video)
        assert calls == [("metadata", "https://youtube.com/watch?v=normal"), ("subs", "https://youtube.com/watch?v=normal")]
        
        # Test upcoming video
        calls.clear()
        def mock_run_metadata_upcoming(url):
            calls.append(("metadata", url))
            class MockCompletedProcess:
                returncode = 0
                stdout = '{"live_status": "upcoming", "release_timestamp": 1781740800}'
                stderr = ""
            return MockCompletedProcess(), {"cookies_used": False}
        download_subtitles.run_yt_dlp_metadata = mock_run_metadata_upcoming
        
        video_upcoming = {"video_id": "test_upcoming", "url": "https://youtube.com/watch?v=upcoming", "transcript_status": "not_started"}
        res_upcoming = download_subtitles.process_video(MockConn(), video_upcoming)
        assert calls == [("metadata", "https://youtube.com/watch?v=upcoming")]
        assert res_upcoming["transcript_status"] == "download_deferred"
        assert res_upcoming["skip_reason"] == "live_event_not_started"
        
    finally:
        download_subtitles.run_yt_dlp_metadata = orig_meta
        download_subtitles.run_yt_dlp_subs = orig_subs


def main() -> int:
    test_build_commands()
    test_classify_using_metadata()
    test_process_video_flow_mocked()
    test_has_no_subtitle_indicators()
    test_only_live_chat()
    test_classify_no_transcript_for_old_video()
    test_classify_deferred_for_live_chat()
    test_classify_live_event()
    print("download_subtitles classify tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
