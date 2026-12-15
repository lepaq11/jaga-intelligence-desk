#!/usr/bin/env python3
"""Vertical clip filter/cmd tests; optional real ffmpeg integration."""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from caption_align import CaptionLine, render_ass  # noqa: E402
from vertical_clip import (  # noqa: E402
    build_ffmpeg_vertical_cmd,
    build_vertical_filter_complex,
    load_clips_config,
)


def test_filter_complex_matches_config():
    cfg = load_clips_config()
    assert int(cfg["width"]) == 720
    assert int(cfg["height"]) == 1280
    fc = build_vertical_filter_complex(
        cfg,
        badge="Meczyki · 15.03.2026",
        title="Jagiellonia gra dobrze",
        footer="źródło: Meczyki · YouTube",
        ass_path="/tmp/captions.ass",
    )
    assert f"scale={cfg['width']}:{cfg['height']}" in fc or f"crop={cfg['width']}:{cfg['height']}" in fc
    assert "gblur=sigma=" in fc
    assert "overlay=(W-w)/2:(H-h)/2" in fc
    assert "drawtext=" in fc
    assert "ass=" in fc
    assert str(cfg.get("video_preset") or "veryfast")
    cmd = build_ffmpeg_vertical_cmd(
        ffmpeg="ffmpeg",
        input_path="/tmp/in.mp4",
        output_path="/tmp/out.mp4",
        cfg=cfg,
        badge="Ch · data",
        title="Tytuł",
        footer="źródło: Ch · YouTube",
        ass_path="/tmp/captions.ass",
    )
    assert cmd[0] == "ffmpeg"
    assert "-filter_complex" in cmd
    assert "-preset" in cmd
    assert cmd[cmd.index("-preset") + 1] == str(cfg["video_preset"])
    assert "-crf" in cmd
    assert cmd[cmd.index("-crf") + 1] == str(int(cfg["crf"]))
    assert "libx264" in cmd
    assert "aac" in cmd


@pytest.mark.integration
def test_ffmpeg_vertical_renders_tiny_clip():
    ffmpeg = "ffmpeg"
    cfg = load_clips_config()
    with tempfile.TemporaryDirectory(prefix="jaga-vclip-") as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "src.mp4"
        # 2s 1280x720 color bars
        subprocess.run(
            [
                ffmpeg, "-y",
                "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(src),
            ],
            check=True,
            capture_output=True,
        )
        ass = tmp_path / "c.ass"
        ass.write_text(
            render_ass(
                [CaptionLine(text="Jagiellonia gra", start=0.0, end=1.5)],
                width=int(cfg["width"]),
                height=int(cfg["height"]),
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
            badge="Test · dziś",
            title="Jagiellonia",
            footer="źródło: Test · YouTube",
            ass_path=str(ass),
        )
        proc = subprocess.run(cmd, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr[-500:]
        assert out.is_file() and out.stat().st_size > 1000
