#!/usr/bin/env python3
"""Build 9:16 vertical clips with overlays + burned-in ASS captions."""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path
from typing import Any

import yaml

from caption_align import CaptionLine
from common import CONFIG_DIR, PROJECT_ROOT

CLIPS_CONFIG_PATH = CONFIG_DIR / "clips.yaml"

_DEFAULTS: dict[str, Any] = {
    "width": 720,
    "height": 1280,
    "video_preset": "veryfast",
    "crf": 23,
    "audio_bitrate": "128k",
    "max_vertical_seconds": 90,
    "font_name": "DejaVu Sans",
    "font_file": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "font_file_bold": "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "caption_max_chars": 32,
    "caption_max_lines": 2,
    "caption_min_seconds": 1.0,
    "caption_max_seconds": 4.0,
    "caption_font_size": 48,
    "caption_margin_v": 220,
    "caption_outline": 4,
    "caption_primary_color": "&H00FFFFFF",
    "caption_outline_color": "&H00000000",
    "caption_highlight_color": "&H0000FFFF",
    "caption_match_threshold": 0.70,
    "banner_font_size": 28,
    "title_font_size": 36,
    "footer_font_size": 24,
    "overlay_margin": 36,
    "blur_sigma": 25,
}


def load_clips_config(path: Path | None = None) -> dict[str, Any]:
    cfg = dict(_DEFAULTS)
    cfg_path = path or CLIPS_CONFIG_PATH
    if cfg_path.is_file():
        with cfg_path.open(encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        if isinstance(raw, dict):
            cfg.update(raw)
    return cfg


def resolve_font_file(cfg: dict[str, Any], *, bold: bool = False) -> str:
    key = "font_file_bold" if bold else "font_file"
    candidate = Path(str(cfg.get(key) or ""))
    if candidate.is_file():
        return str(candidate)
    # Fallbacks
    for p in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else None,
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else None,
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ):
        if p and Path(p).is_file():
            return p
    return str(candidate) if candidate else "DejaVu Sans"


def wrap_title(title: str, *, max_chars: int = 34, max_lines: int = 2) -> str:
    words = (title or "").split()
    if not words:
        return ""
    lines: list[str] = []
    cur: list[str] = []
    length = 0
    for w in words:
        add = len(w) + (1 if cur else 0)
        if cur and length + add > max_chars and len(lines) + 1 < max_lines:
            lines.append(" ".join(cur))
            cur = [w]
            length = len(w)
        elif cur and length + add > max_chars and len(lines) + 1 >= max_lines:
            cur.append(w)
            length += add
        else:
            cur.append(w)
            length += add
    if cur:
        lines.append(" ".join(cur))
    return "\n".join(lines[:max_lines])


def _escape_drawtext(text: str) -> str:
    # ffmpeg drawtext: escape \, :, ', %
    t = (text or "").replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    t = t.replace("%", "%%").replace("\n", "\\n")
    return t


def build_vertical_filter_complex(
    cfg: dict[str, Any],
    *,
    badge: str,
    title: str,
    footer: str,
    ass_path: str | None,
) -> str:
    """One-pass filter: blurred 9:16 bg + centered 16:9 + overlays (+ optional ass)."""
    w = int(cfg["width"])
    h = int(cfg["height"])
    sigma = float(cfg.get("blur_sigma") or 25)
    margin = int(cfg.get("overlay_margin") or 36)
    font = resolve_font_file(cfg, bold=True)
    font_reg = resolve_font_file(cfg, bold=False)
    badge_size = int(cfg.get("banner_font_size") or 28)
    title_size = int(cfg.get("title_font_size") or 36)
    footer_size = int(cfg.get("footer_font_size") or 24)

    title_wrapped = wrap_title(title)
    # Position: badge near top, title below, footer near bottom
    badge_y = margin
    title_y = margin + badge_size + 12
    footer_y = h - margin - footer_size

    parts = [
        f"[0:v]split=2[bg][fg]",
        (
            f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},gblur=sigma={sigma}[bg2]"
        ),
        f"[fg]scale={w}:-2[fg2]",
        f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2[base]",
        (
            f"[base]drawtext=fontfile={font}:fontsize={badge_size}:fontcolor=white:"
            f"borderw=2:bordercolor=black@0.85:x=(w-text_w)/2:y={badge_y}:"
            f"text='{_escape_drawtext(badge)}'[b1]"
        ),
        (
            f"[b1]drawtext=fontfile={font}:fontsize={title_size}:fontcolor=white:"
            f"borderw=3:bordercolor=black@0.9:x=(w-text_w)/2:y={title_y}:"
            f"line_spacing=6:text='{_escape_drawtext(title_wrapped)}'[b2]"
        ),
        (
            f"[b2]drawtext=fontfile={font_reg}:fontsize={footer_size}:fontcolor=white@0.9:"
            f"borderw=2:bordercolor=black@0.8:x=(w-text_w)/2:y={footer_y}:"
            f"text='{_escape_drawtext(footer)}'[over]"
        ),
    ]
    if ass_path:
        # Escape path for filtergraph
        ass_esc = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        fontsdir = str(Path(font).parent).replace("\\", "/").replace(":", "\\:")
        parts.append(f"[over]ass={ass_esc}:fontsdir={fontsdir}[vout]")
    else:
        parts.append("[over]null[vout]")
    return ";".join(parts)


def build_ffmpeg_vertical_cmd(
    *,
    ffmpeg: str,
    input_path: str,
    output_path: str,
    cfg: dict[str, Any],
    badge: str,
    title: str,
    footer: str,
    ass_path: str | None,
) -> list[str]:
    fc = build_vertical_filter_complex(
        cfg, badge=badge, title=title, footer=footer, ass_path=ass_path
    )
    preset = str(cfg.get("video_preset") or "veryfast")
    crf = int(cfg.get("crf") or 23)
    audio_br = str(cfg.get("audio_bitrate") or "128k")
    return [
        ffmpeg,
        "-y",
        "-i",
        input_path,
        "-filter_complex",
        fc,
        "-map",
        "[vout]",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        audio_br,
        "-movflags",
        "+faststart",
        "-shortest",
        output_path,
    ]


def ffmpeg_cmd_preview(cmd: list[str]) -> str:
    return " ".join(shlex.quote(c) for c in cmd)


def captions_to_dicts(captions: list[CaptionLine]) -> list[dict[str, Any]]:
    return [c.to_dict() for c in captions]


def dicts_to_captions(rows: list[dict[str, Any]] | None) -> list[CaptionLine]:
    out: list[CaptionLine] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        cap = CaptionLine.from_dict(r)
        if cap.text.strip():
            out.append(cap)
    return out


def which_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def project_clips_config_path() -> Path:
    return PROJECT_ROOT / "config" / "clips.yaml"
