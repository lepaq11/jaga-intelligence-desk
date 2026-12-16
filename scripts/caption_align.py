#!/usr/bin/env python3
"""Align cleaned transcript words to cue timings for burned-in captions."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from typing import Any, Iterable

from term_disambiguation import fold_polish

# Filler tokens often dropped by cleanup — ignored when scoring match ratio.
_FILLER_FOLDED = frozenset(
    {
        "no",
        "wiesz",
        "tam",
        "jakby",
        "znaczy",
        "eee",
        "yyy",
        "hmm",
        "aha",
        "tego",
        "tak",
        "po prostu",
    }
)

_WORD_RE = re.compile(r"\S+")
_PUNCT_BREAK = set(".,!?;:…—–-")


@dataclass
class TimedWord:
    word: str
    start: float
    end: float


@dataclass
class CaptionLine:
    text: str
    start: float
    end: float

    def to_dict(self) -> dict[str, Any]:
        # Expose newlines to the panel (ASS uses \N internally).
        return {
            "text": (self.text or "").replace("\\N", "\n"),
            "start": self.start,
            "end": self.end,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CaptionLine:
        text = str(raw.get("text") or "").replace("\r\n", "\n").replace("\n", "\\N")
        return cls(
            text=text.strip(),
            start=float(raw.get("start") or 0),
            end=float(raw.get("end") or 0),
        )


def tokenize_words(text: str) -> list[str]:
    return _WORD_RE.findall(text or "")


def _fold_token(token: str) -> str:
    return fold_polish(token).strip(".,!?;:…\"'()[]„”").strip()


def _strip_speaker_marks(text: str) -> str:
    t = (text or "").replace("\xa0", " ")
    t = re.sub(r"^>>\s*", "", t)
    t = re.sub(r"\s*>>\s*", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def words_from_cues(
    cues: Iterable[dict[str, Any]],
    *,
    clip_start: float,
    clip_end: float,
) -> list[TimedWord]:
    """Words from transcript_cues overlapping [clip_start, clip_end] with interpolated times."""
    out: list[TimedWord] = []
    for cue in cues:
        c_start = float(cue.get("start_seconds") or 0)
        c_end = float(cue.get("end_seconds") or c_start)
        if c_end < clip_start or c_start > clip_end:
            continue
        raw = _strip_speaker_marks(str(cue.get("text") or ""))
        if not raw:
            continue
        tokens = tokenize_words(raw)
        if not tokens:
            continue
        # Clamp cue to clip window for interpolation domain
        a = max(c_start, clip_start)
        b = min(c_end, clip_end)
        if b <= a:
            b = a + 0.01
        n = len(tokens)
        for i, tok in enumerate(tokens):
            frac0 = i / n
            frac1 = (i + 1) / n
            # Map relative to full cue, then clamp to clip
            w_start = c_start + (c_end - c_start) * frac0
            w_end = c_start + (c_end - c_start) * frac1
            w_start = max(clip_start, min(clip_end, w_start))
            w_end = max(w_start, min(clip_end, w_end))
            out.append(TimedWord(word=tok, start=w_start, end=w_end))
    return out


def align_cleaned_words(
    cleaned_text: str,
    original_words: list[TimedWord],
    *,
    match_threshold: float = 0.70,
) -> list[TimedWord] | None:
    """Map cleaned tokens onto original cue timings via fold_polish + SequenceMatcher.

    Returns None when fewer than ``match_threshold`` of cleaned content words match.
    """
    cleaned_tokens = tokenize_words(cleaned_text or "")
    if not cleaned_tokens or not original_words:
        return None

    a = [_fold_token(t) for t in cleaned_tokens]
    b = [_fold_token(w.word) for w in original_words]
    sm = SequenceMatcher(a=a, b=b, autojunk=False)

    # Only exact (equal) opcode matches count toward the threshold.
    mapping: dict[int, TimedWord] = {}
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            continue
        for di, dj in zip(range(i1, i2), range(j1, j2)):
            mapping[di] = original_words[dj]

    content_idxs = [
        i
        for i, tok in enumerate(cleaned_tokens)
        if _fold_token(tok) not in _FILLER_FOLDED and _fold_token(tok)
    ]
    if not content_idxs:
        content_idxs = list(range(len(cleaned_tokens)))
    matched = sum(1 for i in content_idxs if i in mapping)
    ratio = matched / max(len(content_idxs), 1)
    if ratio < float(match_threshold):
        return None

    timed: list[TimedWord] = []
    for i, tok in enumerate(cleaned_tokens):
        src = mapping.get(i)
        if src is None:
            # Interpolate from neighbours that did match
            prev = next((mapping[j] for j in range(i - 1, -1, -1) if j in mapping), None)
            nxt = next(
                (mapping[j] for j in range(i + 1, len(cleaned_tokens)) if j in mapping),
                None,
            )
            if prev and nxt:
                start = (prev.end + nxt.start) / 2.0
                end = min(nxt.start, start + 0.25)
            elif prev:
                start, end = prev.end, prev.end + 0.2
            elif nxt:
                start, end = max(0.0, nxt.start - 0.2), nxt.start
            else:
                continue
            timed.append(TimedWord(word=tok, start=start, end=max(end, start + 0.05)))
        else:
            timed.append(TimedWord(word=tok, start=src.start, end=src.end))
    return timed or None


def _prefer_break_after(token: str) -> bool:
    t = token.rstrip()
    return bool(t) and t[-1] in _PUNCT_BREAK


def pack_caption_screens(
    timed_words: list[TimedWord],
    *,
    max_chars: int = 32,
    max_lines: int = 2,
    min_seconds: float = 1.0,
    max_seconds: float = 4.0,
    clip_start: float = 0.0,
    clip_end: float | None = None,
) -> list[CaptionLine]:
    """Split timed words into 1–2 line screens (≤ max_chars per line)."""
    if not timed_words:
        return []
    if clip_end is None:
        clip_end = timed_words[-1].end

    # Group into screens by char budget (with optional mid-screen newline)
    screens: list[list[TimedWord]] = []
    current: list[TimedWord] = []
    line_len = 0
    lines_used = 1

    def flush() -> None:
        nonlocal current, line_len, lines_used
        if current:
            screens.append(current)
        current = []
        line_len = 0
        lines_used = 1

    for w in timed_words:
        token = w.word
        need = len(token) + (1 if current and line_len > 0 else 0)
        if current and line_len + need > max_chars:
            if lines_used < max_lines:
                # Start second line
                lines_used += 1
                line_len = len(token)
                current.append(w)
                continue
            flush()
            current = [w]
            line_len = len(token)
            lines_used = 1
            continue
        if current:
            line_len += 1 + len(token)
        else:
            line_len = len(token)
        current.append(w)
        if _prefer_break_after(token) and line_len >= max(8, max_chars // 2):
            if lines_used >= max_lines or line_len >= max_chars - 4:
                flush()
    flush()

    # Build CaptionLine with relative times (clip-zero) and duration clamps
    lines_out: list[CaptionLine] = []
    for idx, group in enumerate(screens):
        text = _format_screen_text(group, max_chars=max_chars, max_lines=max_lines)
        abs_start = group[0].start
        if idx + 1 < len(screens):
            abs_end = screens[idx + 1][0].start
        else:
            abs_end = max(group[-1].end, abs_start + min_seconds)
        # Shift to clip-relative
        rel_start = max(0.0, abs_start - clip_start)
        rel_end = max(rel_start, abs_end - clip_start)
        dur = rel_end - rel_start
        if dur < min_seconds:
            rel_end = rel_start + min_seconds
        if rel_end - rel_start > max_seconds:
            rel_end = rel_start + max_seconds
        clip_dur = max(0.0, float(clip_end) - float(clip_start))
        if clip_dur > 0:
            rel_end = min(rel_end, clip_dur)
            rel_start = min(rel_start, max(0.0, rel_end - 0.05))
        lines_out.append(CaptionLine(text=text, start=rel_start, end=rel_end))

    # Ensure non-overlapping monotonic ends
    for i in range(len(lines_out) - 1):
        if lines_out[i].end > lines_out[i + 1].start:
            lines_out[i].end = lines_out[i + 1].start
        if lines_out[i].end <= lines_out[i].start:
            lines_out[i].end = lines_out[i].start + 0.05
    return lines_out


def _format_screen_text(
    words: list[TimedWord], *, max_chars: int, max_lines: int
) -> str:
    tokens = [w.word for w in words]
    if max_lines <= 1:
        return " ".join(tokens)
    # Greedy fill first line, rest on second
    line1: list[str] = []
    line2: list[str] = []
    length = 0
    for tok in tokens:
        add = len(tok) + (1 if line1 else 0)
        if not line2 and length + add <= max_chars:
            line1.append(tok)
            length += add
        else:
            line2.append(tok)
    if line2:
        return " ".join(line1) + "\\N" + " ".join(line2)
    return " ".join(line1)


def captions_from_cues_fallback(
    cues: Iterable[dict[str, Any]],
    *,
    clip_start: float,
    clip_end: float,
    max_chars: int = 32,
    max_lines: int = 2,
    min_seconds: float = 1.0,
    max_seconds: float = 4.0,
    dedupe: bool = True,
) -> list[CaptionLine]:
    """Fallback: caption screens from original cues (deduped), clip-relative times."""
    from clean_segments import dedupe_rolling_captions

    chunks: list[tuple[str, float, float]] = []
    for cue in cues:
        c_start = float(cue.get("start_seconds") or 0)
        c_end = float(cue.get("end_seconds") or c_start)
        if c_end < clip_start or c_start > clip_end:
            continue
        raw = _strip_speaker_marks(str(cue.get("text") or ""))
        if dedupe:
            raw = dedupe_rolling_captions(raw)
        raw = _strip_speaker_marks(raw)
        if not raw:
            continue
        a = max(c_start, clip_start)
        b = min(c_end, clip_end)
        if b <= a:
            continue
        chunks.append((raw, a, b))

    # Convert each cue chunk into timed words then pack (keeps cue boundaries soft)
    words: list[TimedWord] = []
    for text, a, b in chunks:
        toks = tokenize_words(text)
        if not toks:
            continue
        n = len(toks)
        for i, tok in enumerate(toks):
            w0 = a + (b - a) * (i / n)
            w1 = a + (b - a) * ((i + 1) / n)
            words.append(TimedWord(word=tok, start=w0, end=w1))
    return pack_caption_screens(
        words,
        max_chars=max_chars,
        max_lines=max_lines,
        min_seconds=min_seconds,
        max_seconds=max_seconds,
        clip_start=clip_start,
        clip_end=clip_end,
    )


def build_caption_lines(
    *,
    cues: list[dict[str, Any]],
    clip_start: float,
    clip_end: float,
    cleaned_text: str | None = None,
    max_chars: int = 32,
    max_lines: int = 2,
    min_seconds: float = 1.0,
    max_seconds: float = 4.0,
    match_threshold: float = 0.70,
) -> tuple[list[CaptionLine], str]:
    """Return (lines, source) where source is 'cleaned' or 'cues_fallback'."""
    original = words_from_cues(cues, clip_start=clip_start, clip_end=clip_end)
    if cleaned_text and cleaned_text.strip():
        aligned = align_cleaned_words(
            cleaned_text, original, match_threshold=match_threshold
        )
        if aligned:
            lines = pack_caption_screens(
                aligned,
                max_chars=max_chars,
                max_lines=max_lines,
                min_seconds=min_seconds,
                max_seconds=max_seconds,
                clip_start=clip_start,
                clip_end=clip_end,
            )
            if lines:
                return lines, "cleaned"
    lines = captions_from_cues_fallback(
        cues,
        clip_start=clip_start,
        clip_end=clip_end,
        max_chars=max_chars,
        max_lines=max_lines,
        min_seconds=min_seconds,
        max_seconds=max_seconds,
    )
    return lines, "cues_fallback"


def _ass_time(seconds: float) -> str:
    s = max(0.0, float(seconds))
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    sec = s % 60
    return f"{h}:{m:02d}:{sec:05.2f}"


def _ass_escape(text: str) -> str:
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\n", "\\N")
    )


def highlight_ass_text(
    text: str,
    terms: list[str],
    *,
    highlight_color: str = "&H0000FFFF",
    primary_color: str = "&H00FFFFFF",
    find_spans=None,
) -> str:
    """Wrap Jaga-term spans in ASS colour overrides. ``text`` may contain ``\\N``."""
    if not text:
        return ""
    # Work line-by-line (ASS \\N)
    parts = text.split("\\N")
    out_parts: list[str] = []
    for part in parts:
        plain = part
        spans: list[tuple[int, int]] = []
        if find_spans is not None:
            spans = find_spans(plain, terms) or []
        else:
            # Simple fold-aware word-start search without panel dependency
            folded = fold_polish(plain)
            for term in terms:
                needle = fold_polish(term)
                if len(needle) < 2:
                    continue
                pos = 0
                while True:
                    idx = folded.find(needle, pos)
                    if idx < 0:
                        break
                    if idx > 0 and folded[idx - 1].isalpha():
                        pos = idx + 1
                        continue
                    end = idx + len(needle)
                    while end < len(folded) and folded[end].isalpha():
                        end += 1
                    spans.append((idx, end))
                    pos = idx + max(1, len(needle))
            spans.sort()
            merged: list[tuple[int, int]] = []
            for a, b in spans:
                if merged and a <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], b))
                else:
                    merged.append((a, b))
            spans = merged
        if not spans:
            out_parts.append(_ass_escape(plain))
            continue
        buf = ""
        cursor = 0
        for a, b in spans:
            buf += _ass_escape(plain[cursor:a])
            buf += "{\\c" + highlight_color + "&}"
            buf += _ass_escape(plain[a:b])
            buf += "{\\c" + primary_color + "&}"
            cursor = b
        buf += _ass_escape(plain[cursor:])
        out_parts.append(buf)
    return "\\N".join(out_parts)


def render_ass(
    captions: list[CaptionLine],
    *,
    width: int = 720,
    height: int = 1280,
    font_name: str = "DejaVu Sans",
    font_size: int = 48,
    margin_v: int = 220,
    outline: int = 4,
    primary_color: str = "&H00FFFFFF",
    outline_color: str = "&H00000000",
    highlight_color: str = "&H0000FFFF",
    highlight_terms: list[str] | None = None,
    find_spans=None,
) -> str:
    """Build ASS document for burned-in captions (PlayRes = frame size)."""
    terms = highlight_terms or []
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {int(width)}
PlayResY: {int(height)}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font_name},{int(font_size)},{primary_color}&,{primary_color}&,{outline_color}&,{outline_color}&,-1,0,0,0,100,100,0,0,1,{int(outline)},0,2,40,40,{int(margin_v)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    for cap in captions:
        body = highlight_ass_text(
            cap.text,
            terms,
            highlight_color=highlight_color,
            primary_color=primary_color,
            find_spans=find_spans,
        )
        events.append(
            f"Dialogue: 0,{_ass_time(cap.start)},{_ass_time(cap.end)},Caption,,0,0,0,,{body}"
        )
    return header + "\n".join(events) + "\n"


def default_banner_title(key_sentences: list[str] | None, fallback: str = "") -> str:
    for s in key_sentences or []:
        t = str(s or "").strip()
        if t:
            # First sentence only
            m = re.split(r"(?<=[.!?…])\s+", t, maxsplit=1)
            return m[0].strip()
    return (fallback or "").strip()
