#!/usr/bin/env python3
"""Build 9:16 vertical clips with ASS overlays + burned-in captions."""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path
from typing import Any

import yaml

from caption_align import (  # noqa: F401
    CaptionLine,
    _ass_escape,
    _ass_time,
    highlight_ass_text,
)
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
    "caption_margin_v": 200,
    "caption_outline": 4,
    "caption_primary_color": "&H00FFFFFF",
    "caption_outline_color": "&H00000000",
    "caption_highlight_color": "&H0000FFFF",
    "caption_match_threshold": 0.70,
    "badge_font_size": 28,
    "badge_margin_v": 40,
    "title_font_size": 36,
    "title_min_font_size": 24,
    "title_margin_v": 78,
    "title_max_lines": 3,
    "title_outline": 3,
    "footer_font_size": 24,
    "footer_margin_v": 36,
    "overlay_margin_l": 40,
    "overlay_margin_r": 40,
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
    for p in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else None,
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else None,
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ):
        if p and Path(p).is_file():
            return p
    return str(candidate) if candidate else "DejaVu Sans"


def _max_chars_for_font(cfg: dict[str, Any], font_size: int) -> int:
    """Rough chars-per-line for PlayRes width minus side margins."""
    width = int(cfg.get("width") or 720)
    ml = int(cfg.get("overlay_margin_l") or 40)
    mr = int(cfg.get("overlay_margin_r") or 40)
    usable = max(80, width - ml - mr)
    # ~0.55em average glyph width for bold sans
    return max(12, int(usable / max(8.0, float(font_size) * 0.55)))


def _with_ellipsis(line: str, *, max_chars: int) -> str:
    """Append … keeping a word-boundary line within max_chars."""
    text = (line or "").rstrip()
    if text.endswith("…"):
        return text
    if len(text) + 1 <= max_chars:
        return text + "…"
    parts = text.split()
    while parts and len(" ".join(parts)) + 1 > max_chars:
        parts.pop()
    return (" ".join(parts) + "…") if parts else "…"


def wrap_title_lines(
    title: str,
    *,
    max_chars: int,
    max_lines: int = 3,
) -> list[str]:
    """Word-wrap from the start; at most ``max_lines`` (last line may end with …).

    Lines fill in order. When the title does not fit, keep the beginning and
    truncate the *last* line at a word boundary with ``…`` — never replace a
    full middle line with leftover words from the end.
    """
    words = (title or "").split()
    if not words:
        return []
    max_chars = max(1, int(max_chars))
    max_lines = max(1, int(max_lines))

    lines: list[str] = []
    cur: list[str] = []
    length = 0
    i = 0
    while i < len(words):
        w = words[i]
        add = len(w) + (1 if cur else 0)
        if cur and length + add > max_chars:
            # Current line is full — flush it.
            if len(lines) + 1 >= max_lines:
                # This is the final allowed line; drop the rest with ….
                lines.append(_with_ellipsis(" ".join(cur), max_chars=max_chars))
                return lines[:max_lines]
            lines.append(" ".join(cur))
            cur = []
            length = 0
            continue
        if not cur and len(w) > max_chars:
            # Single overlong token on an empty line.
            if len(lines) + 1 >= max_lines:
                lines.append(w[: max(1, max_chars - 1)] + "…")
                return lines[:max_lines]
            lines.append(w[:max_chars])
            i += 1
            continue
        cur.append(w)
        length += add
        i += 1

    if cur:
        lines.append(" ".join(cur))
    return lines[:max_lines]


def fit_title_for_ass(title: str, cfg: dict[str, Any]) -> tuple[str, int]:
    """Return (ASS text with \\N, font_size). Shrink font or truncate to ≤ max_lines."""
    max_lines = int(cfg.get("title_max_lines") or 3)
    base = int(cfg.get("title_font_size") or 36)
    min_size = int(cfg.get("title_min_font_size") or 24)
    if min_size > base:
        min_size = base

    raw = (title or "").strip()
    if not raw:
        return "", base

    chosen_lines: list[str] = []
    chosen_size = min_size
    for size in range(base, min_size - 1, -2):
        max_chars = _max_chars_for_font(cfg, size)
        lines = wrap_title_lines(raw, max_chars=max_chars, max_lines=max_lines)
        chosen_lines, chosen_size = lines, size
        if "…" not in "".join(lines) and len(lines) <= max_lines:
            return "\\N".join(lines), size
    return "\\N".join(chosen_lines), chosen_size


def build_vertical_ass(
    captions: list[CaptionLine],
    *,
    cfg: dict[str, Any],
    duration: float,
    badge: str,
    title: str,
    footer: str,
    highlight_terms: list[str] | None = None,
    find_spans=None,
) -> str:
    """Full ASS: Badge + Title + Footer (0..duration) + timed captions."""
    width = int(cfg.get("width") or 720)
    height = int(cfg.get("height") or 1280)
    font_name = str(cfg.get("font_name") or "DejaVu Sans")
    primary = str(cfg.get("caption_primary_color") or "&H00FFFFFF")
    outline_c = str(cfg.get("caption_outline_color") or "&H00000000")
    highlight = str(cfg.get("caption_highlight_color") or "&H0000FFFF")
    ml = int(cfg.get("overlay_margin_l") or 40)
    mr = int(cfg.get("overlay_margin_r") or 40)
    dur = max(0.05, float(duration))

    title_body, title_size = fit_title_for_ass(title, cfg)
    badge_size = int(cfg.get("badge_font_size") or 28)
    footer_size = int(cfg.get("footer_font_size") or 24)
    cap_size = int(cfg.get("caption_font_size") or 48)
    badge_mv = int(cfg.get("badge_margin_v") or 40)
    title_mv = int(cfg.get("title_margin_v") or 78)
    footer_mv = int(cfg.get("footer_margin_v") or 36)
    cap_mv = int(cfg.get("caption_margin_v") or 200)
    title_outline = int(cfg.get("title_outline") or 3)
    cap_outline = int(cfg.get("caption_outline") or 4)

    # WrapStyle 0 = smart wrapping (libass); we still pre-wrap title to ≤3 lines.
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Badge,{font_name},{badge_size},{primary}&,{primary}&,{outline_c}&,{outline_c}&,-1,0,0,0,100,100,0,0,1,2,0,8,{ml},{mr},{badge_mv},1
Style: Title,{font_name},{title_size},{primary}&,{primary}&,{outline_c}&,{outline_c}&,-1,0,0,0,100,100,0,0,1,{title_outline},0,8,{ml},{mr},{title_mv},1
Style: Footer,{font_name},{footer_size},{primary}&,{primary}&,{outline_c}&,{outline_c}&,0,0,0,0,100,100,0,0,1,2,0,2,{ml},{mr},{footer_mv},1
Style: Caption,{font_name},{cap_size},{primary}&,{primary}&,{outline_c}&,{outline_c}&,-1,0,0,0,100,100,0,0,1,{cap_outline},0,2,{ml},{mr},{cap_mv},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    end_t = _ass_time(dur)
    events: list[str] = []
    if badge and str(badge).strip():
        events.append(
            f"Dialogue: 0,0:00:00.00,{end_t},Badge,,0,0,0,,{_ass_escape(str(badge).strip())}"
        )
    if title_body:
        # title_body already uses \N; escape braces/backslashes per line
        parts = title_body.split("\\N")
        escaped = "\\N".join(_ass_escape(p) for p in parts)
        events.append(f"Dialogue: 0,0:00:00.00,{end_t},Title,,0,0,0,,{escaped}")
    if footer and str(footer).strip():
        events.append(
            f"Dialogue: 0,0:00:00.00,{end_t},Footer,,0,0,0,,{_ass_escape(str(footer).strip())}"
        )

    terms = highlight_terms or []
    for cap in captions:
        body = highlight_ass_text(
            cap.text,
            terms,
            highlight_color=highlight,
            primary_color=primary,
            find_spans=find_spans,
        )
        events.append(
            f"Dialogue: 0,{_ass_time(cap.start)},{_ass_time(cap.end)},Caption,,0,0,0,,{body}"
        )

    return header + "\n".join(events) + "\n"


def build_vertical_filter_complex(
    cfg: dict[str, Any],
    *,
    ass_path: str,
) -> str:
    """Blurred 9:16 background + centered 16:9 + single ass filter (no drawtext)."""
    w = int(cfg["width"])
    h = int(cfg["height"])
    sigma = float(cfg.get("blur_sigma") or 25)
    font = resolve_font_file(cfg, bold=True)
    ass_esc = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    fontsdir = str(Path(font).parent).replace("\\", "/").replace(":", "\\:")
    return ";".join(
        [
            "[0:v]split=2[bg][fg]",
            (
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},gblur=sigma={sigma}[bg2]"
            ),
            f"[fg]scale={w}:-2[fg2]",
            "[bg2][fg2]overlay=(W-w)/2:(H-h)/2[base]",
            f"[base]ass={ass_esc}:fontsdir={fontsdir}[vout]",
        ]
    )


def build_ffmpeg_vertical_cmd(
    *,
    ffmpeg: str,
    input_path: str,
    output_path: str,
    cfg: dict[str, Any],
    ass_path: str,
) -> list[str]:
    fc = build_vertical_filter_complex(cfg, ass_path=ass_path)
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


# Re-export for callers that previously used wrap_title
def wrap_title(title: str, *, max_chars: int = 34, max_lines: int = 3) -> str:
    return "\\N".join(wrap_title_lines(title, max_chars=max_chars, max_lines=max_lines))
