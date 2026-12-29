"""Cleaned episode transcripts: build on the worker, render on the server.

The worker transcribes the original audio, so its timestamps include the ads.
`clean_transcript` drops everything inside the final cut ranges and shifts the
rest onto the ad-free timeline, using the exact keep segments ffmpeg rendered.
"""

import difflib
import html
import json
import math
import re

from src.pipeline.name_hints import name_hints

# Server-side bound on a stored transcript. A 4h episode is well under 2 MB.
MAX_TRANSCRIPT_BYTES = 10 * 1024 * 1024

# How close a run of transcript words must be to a show-note name to be
# respelled. Short names need a closer match: one letter off in five ("Brisk",
# "Brick") is as likely a different word as a misheard name.
_NAME_SIMILARITY = 0.8
_SHORT_NAME_SIMILARITY = 0.85
_SHORT_NAME_LENGTH = 6
_MIN_NAME_LENGTH = 4
_WORD = re.compile(r"[A-Za-z][\w'’-]*")
_SENTENCE_END = re.compile(r"[.!?]['\"”’)]*\s*$")
_POSSESSIVE_SUFFIX = re.compile(r"['’]s$")

# Gap between segments that starts a new paragraph on the web page.
_PARAGRAPH_GAP = 2.0
# Longest run of segments in one paragraph when nobody pauses.
_PARAGRAPH_MAX_SECONDS = 90.0


def clean_transcript(
    segments: list[dict], keep_segments: list[tuple[float, float]]
) -> list[dict]:
    """Return segments on the ad-free timeline.

    A word survives when its midpoint lies inside a keep segment. Segments
    without word timings use their own midpoint. Times are clamped to the keep
    segment that holds the midpoint, then offset by the audio kept before it.
    """
    keeps = sorted((float(s), float(e)) for s, e in keep_segments)
    offsets = []
    total = 0.0
    for s, e in keeps:
        offsets.append(total)
        total += e - s

    def locate(t: float) -> int | None:
        for i, (s, e) in enumerate(keeps):
            if s <= t < e or (t == e and math.isinf(e)):
                return i
        return None

    def shift(t: float, i: int) -> float:
        s, e = keeps[i]
        return round(offsets[i] + min(max(t, s), e) - s, 2)

    out = []
    for seg in segments:
        words = seg.get("words") or []
        if words:
            kept = []
            for w in words:
                i = locate((float(w["start"]) + float(w["end"])) / 2)
                if i is not None:
                    kept.append(
                        (
                            shift(float(w["start"]), i),
                            shift(float(w["end"]), i),
                            w["word"],
                        )
                    )
            if not kept:
                continue
            text = "".join(w for _, _, w in kept).strip()
            if text:
                out.append({"start": kept[0][0], "end": kept[-1][1], "text": text})
            continue
        i = locate((float(seg["start"]) + float(seg["end"])) / 2)
        text = str(seg.get("text", "")).strip()
        if i is not None and text:
            out.append(
                {
                    "start": shift(float(seg["start"]), i),
                    "end": shift(float(seg["end"]), i),
                    "text": text,
                }
            )
    return out


def correct_names(
    segments: list[dict], title: str, description: str | None
) -> list[dict]:
    """Respell names in a finished transcript the way the show notes spell them.

    Runs after classification and cutting, at render time, so it can never
    change what the ad classifier reads. A name is matched as a whole: "Brandy
    Carlyle" becomes "Brandi Carlile", but a lone "Michel" never borrows the
    surname of a different person in the notes. Candidates must be capitalized
    and start mid-sentence, where Whisper capitalizes names and little else.
    """
    hints = name_hints(title, description)
    if not hints:
        return segments
    phrases = [p.split() for p in hints.split(", ")]
    phrases = [p for p in phrases if len(" ".join(p)) >= _MIN_NAME_LENGTH]
    if not phrases:
        return segments
    known = {" ".join(p).lower() for p in phrases}
    by_length: dict[int, list[list[str]]] = {}
    for p in phrases:
        by_length.setdefault(len(p), []).append(p)

    def best(words: list[str]) -> list[str] | None:
        low = " ".join(words).lower()
        if low in known:
            return None
        match, score = None, 0.0
        for phrase in by_length.get(len(words), []):
            key = " ".join(phrase).lower()
            if key[0] != low[0] or abs(len(key) - len(low)) > 2:
                continue
            # "America"/"American", "Daniel"/"Danielle": a different word.
            if key.startswith(low) or low.startswith(key):
                continue
            ratio = difflib.SequenceMatcher(None, low, key).ratio()
            short = min(len(low), len(key)) < _SHORT_NAME_LENGTH
            floor = _SHORT_NAME_SIMILARITY if short else _NAME_SIMILARITY
            if ratio >= floor and ratio > score:
                match, score = phrase, ratio
        return match

    longest = max(by_length)
    out = []
    previous_text = ""
    for seg in segments:
        text = seg["text"]
        matches = list(_WORD.finditer(text))
        pieces = []
        cursor = 0
        i = 0
        while i < len(matches):
            m = matches[i]
            before = (previous_text + " " + text[: m.start()]).rstrip()
            eligible = (
                m.group(0)[0].isupper() and before and not _SENTENCE_END.search(before)
            )
            replaced = False
            for n in range(min(longest, len(matches) - i), 0, -1) if eligible else ():
                run = matches[i : i + n]
                # A name is one capitalized run with only spaces between words.
                if any(not w.group(0)[0].isupper() for w in run) or any(
                    text[a.end() : b.start()] != " " for a, b in zip(run, run[1:])
                ):
                    continue
                words = [w.group(0) for w in run]
                suffix = _POSSESSIVE_SUFFIX.search(words[-1])
                if suffix:
                    words[-1] = words[-1][: suffix.start()]
                name = best(words)
                if name:
                    pieces.append(text[cursor : m.start()])
                    pieces.append(" ".join(name) + (suffix.group(0) if suffix else ""))
                    cursor = run[-1].end()
                    i += n
                    replaced = True
                    break
            if not replaced:
                i += 1
        pieces.append(text[cursor:])
        out.append({**seg, "text": "".join(pieces)})
        previous_text = text
    return out


def parse_stored(raw: bytes) -> list[dict]:
    """Validate an uploaded cleaned transcript. Raises ValueError if malformed."""
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("transcript must be a JSON list")
    segments = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("transcript segment must be an object")
        segments.append(
            {
                "start": float(item["start"]),
                "end": float(item["end"]),
                "text": str(item["text"]),
            }
        )
    return segments


def _clock(t: float) -> str:
    """WebVTT cue time, HH:MM:SS.mmm."""
    ms = int(round(max(t, 0.0) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _short(t: float) -> str:
    total = int(max(t, 0.0))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def paragraphs(segments: list[dict]) -> list[tuple[float, str]]:
    """Group segments into (start, text) paragraphs at pauses."""
    paras: list[tuple[float, list[str]]] = []
    last_end = None
    for seg in segments:
        start = seg["start"]
        if (
            not paras
            or (last_end is not None and start - last_end >= _PARAGRAPH_GAP)
            or start - paras[-1][0] >= _PARAGRAPH_MAX_SECONDS
        ):
            paras.append((start, []))
        paras[-1][1].append(seg["text"])
        last_end = seg["end"]
    return [(start, " ".join(texts)) for start, texts in paras]


def render_txt(title: str, segments: list[dict]) -> str:
    lines = [title, ""]
    for start, text in paragraphs(segments):
        lines.append(f"[{_short(start)}] {text}")
        lines.append("")
    return "\n".join(lines)


def render_vtt(segments: list[dict]) -> str:
    lines = ["WEBVTT", ""]
    for seg in segments:
        end = max(seg["end"], seg["start"] + 0.01)
        lines.append(f"{_clock(seg['start'])} --> {_clock(end)}")
        lines.append(seg["text"].replace("-->", "->"))
        lines.append("")
    return "\n".join(lines)


def render_html(title: str, segments: list[dict]) -> str:
    t = html.escape(title)
    body = "\n".join(
        f'<p><span class="t">{_short(start)}</span> {html.escape(text)}</p>'
        for start, text in paragraphs(segments)
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="robots" content="noindex, nofollow">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{t}</title>
<style>
body {{ font: 17px/1.55 -apple-system, system-ui, sans-serif; max-width: 42em; margin: 1.5em auto; padding: 0 1em; color: #222; }}
.t {{ color: #888; font-size: 0.8em; font-variant-numeric: tabular-nums; margin-right: 0.4em; }}
@media (prefers-color-scheme: dark) {{ body {{ background: #111; color: #ddd; }} }}
</style>
</head>
<body>
<h1>{t}</h1>
{body}
</body>
</html>
"""
