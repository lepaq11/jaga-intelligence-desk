#!/usr/bin/env python3
"""Vertical clip filter/ASS tests; optional real ffmpeg integration."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from caption_align import CaptionLine, _ass_escape  # noqa: E402
from vertical_clip import (  # noqa: E402
    build_ffmpeg_vertical_cmd,
    build_vertical_ass,
    build_vertical_filter_complex,
    fit_title_for_ass,
    load_clips_config,
    wrap_title_lines,
)


def test_filter_complex_no_drawtext():
    cfg = load_clips_config()
    assert int(cfg["width"]) == 720
    assert int(cfg["height"]) == 1280
    fc = build_vertical_filter_complex(cfg, ass_path="/tmp/captions.ass")
    assert f"crop={cfg['width']}:{cfg['height']}" in fc
    assert "gblur=sigma=" in fc
    assert "overlay=(W-w)/2:(H-h)/2" in fc
    assert "ass=" in fc
    assert "drawtext" not in fc
    cmd = build_ffmpeg_vertical_cmd(
        ffmpeg="ffmpeg",
        input_path="/tmp/in.mp4",
        output_path="/tmp/out.mp4",
        cfg=cfg,
        ass_path="/tmp/captions.ass",
    )
    assert "-preset" in cmd
    assert cmd[cmd.index("-preset") + 1] == str(cfg["video_preset"])
    assert cmd[cmd.index("-crf") + 1] == str(int(cfg["crf"]))
    assert "libx264" in cmd and "aac" in cmd
    assert "drawtext" not in " ".join(cmd)


def test_ass_escapes_special_chars_and_polish():
    cfg = load_clips_config()
    title = 'Meczyki: "Jaga" 100% {transfer} \'zimowy\' — Białystok'
    ass = build_vertical_ass(
        [CaptionLine(text="Jagiellonia gra", start=0.2, end=1.5)],
        cfg=cfg,
        duration=3.0,
        badge="Kanał · 15.03.2026",
        title=title,
        footer="źródło: Meczyki · YouTube",
        highlight_terms=["Jagiellonia"],
    )
    assert "Style: Badge," in ass
    assert "Style: Title," in ass
    assert "Style: Footer," in ass
    assert "Style: Caption," in ass
    assert "WrapStyle: 0" in ass
    # Braces must not appear unescaped as ASS overrides
    assert "{transfer}" not in ass
    assert "(transfer)" in ass
    assert _ass_escape("{") == "("
    assert "100%" in ass or "100" in ass
    assert "Białystok" in ass
    assert "źródło:" in ass
    assert "Dialogue: 0,0:00:00.00," in ass
    assert ",Title,," in ass
    assert "&H0000FFFF" in ass  # caption highlight


def test_long_title_at_most_three_lines():
    cfg = load_clips_config()
    long_title = (
        "Jagiellonia Białystok przygotowuje bardzo ważny transfer zimowy "
        "z udziałem kilku zawodników i sztabu szkoleniowego na kolejny sezon "
        "w Ekstraklasie oraz pucharach europejskich"
    )
    body, size = fit_title_for_ass(long_title, cfg)
    assert size >= int(cfg["title_min_font_size"])
    assert size <= int(cfg["title_font_size"])
    lines = body.split("\\N")
    assert 1 <= len(lines) <= int(cfg.get("title_max_lines") or 3)
    wrapped = wrap_title_lines(long_title, max_chars=20, max_lines=3)
    assert len(wrapped) <= 3


def test_title_truncates_end_keeps_beginning():
    """Overflow must not overwrite the last full line with leftover end words."""
    title = (
        "Fajnie, że Jagiellonia się odbiła i Siemieniec mówi o formie drużyny "
        "przed meczem z Pogonią w Szczecinie w niedzielę"
    )
    lines = wrap_title_lines(title, max_chars=28, max_lines=3)
    assert len(lines) == 3
    assert lines[0].startswith("Fajnie")
    # Ordered prefix of the title — middle must remain, not jump to the ending.
    joined = " ".join(lines).rstrip("…")
    assert "odbiła" in joined or "Siemieniec" in joined
    assert lines[-1].endswith("…")
    # Must not replace line 3 with only the sentence ending.
    assert lines[-1] != "Szczecinie w niedzielę"
    assert not lines[-1].startswith("Szczecinie")
    assert "niedzielę" not in lines[-1]
    # Smaller font first: at generous width this title fits without ellipsis.
    cfg = load_clips_config()
    body, size = fit_title_for_ass(title, cfg)
    fitted = body.split("\\N")
    assert len(fitted) <= 3
    if "…" in body:
        assert body.split("\\N")[-1].endswith("…")
        assert not body.split("\\N")[-1].startswith("Szczecinie")
    else:
        assert size <= int(cfg["title_font_size"])
        assert "niedzielę" in body


@pytest.mark.integration
def test_ffmpeg_vertical_renders_special_title_720x1280():
    ffmpeg = "ffmpeg"
    cfg = load_clips_config()
    with tempfile.TemporaryDirectory(prefix="jaga-vclip-") as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "src.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=1280x720:rate=25",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100",
                "-t",
                "3",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(src),
            ],
            check=True,
            capture_output=True,
        )
        title = (
            'Komentarz: "Jaga" 50% szans — transfer {zima} \'2026\' w Białymstoku '
            "i kolejne wzmocnienia na rundę wiosenną Ekstraklasy"
        )
        ass_path = tmp_path / "c.ass"
        ass_path.write_text(
            build_vertical_ass(
                [CaptionLine(text="Jagiellonia gra dobrze", start=0.0, end=2.0)],
                cfg=cfg,
                duration=3.0,
                badge="Test · dziś",
                title=title,
                footer="źródło: Test · YouTube",
                highlight_terms=["Jagiellonia"],
            ),
            encoding="utf-8",
        )
        out = tmp_path / "out.mp4"
        cmd = build_ffmpeg_vertical_cmd(
            ffmpeg=ffmpeg,
            input_path=str(src),
            output_path=str(out),
            cfg=cfg,
            ass_path=str(ass_path),
        )
        proc = subprocess.run(cmd, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr[-800:]
        assert out.is_file() and out.stat().st_size > 1000
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "json",
                str(out),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(probe.stdout)
        stream = info["streams"][0]
        assert int(stream["width"]) == 720
        assert int(stream["height"]) == 1280
