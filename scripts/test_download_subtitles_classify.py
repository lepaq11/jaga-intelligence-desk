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


def main() -> int:
    test_has_no_subtitle_indicators()
    test_only_live_chat()
    test_classify_no_transcript_for_old_video()
    test_classify_deferred_for_live_chat()
    test_classify_live_event()
    print("download_subtitles classify tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
