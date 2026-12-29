"""A/B check: do show-note name hints change what the ad classifier reads?

Transcribes labeled eval audio twice with the production Whisper settings, once
plain and once with `name_hints()` as hotwords, then compares the two word
streams inside the reference remove and keep spans of the classification eval
cases. Reference spans come from the saved eval transcripts' word timestamps.

    uv run python experiments/name-hints/ab.py [--out data/name-hints]

Audio is read from the main checkout's gitignored `data/`; pass --data to
point elsewhere. Results go to gitignored `data/name-hints/`.
"""

import argparse
import difflib
import gzip
import json
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.pipeline.name_hints import name_hints  # noqa: E402

EVAL = ROOT / "experiments" / "classification"

# eval transcript -> (audio file under data/, feed file under data/, title)
SOURCES = {
    "ologies": (
        "slicing-real/original.mp3",
        "slicing-real/feed.xml",
        "Party Psychology",
    ),
    "ezra_closing": (
        "classification-eval/ezra/closing.wav",
        "classification-eval/ezra/feed.xml",
        "Best Of: The Tao of Rick Rubin",
    ),
}


def episode_notes(feed: Path, title: str) -> tuple[str, str]:
    for item in ET.parse(feed).getroot().iter("item"):
        if title in (item.findtext("title") or ""):
            return item.findtext("title") or "", item.findtext("description") or ""
    raise SystemExit(f"{title!r} not in {feed}")


def transcribe(audio: Path, hotwords: str | None) -> list[dict]:
    from faster_whisper import WhisperModel

    model = WhisperModel("base", compute_type="int8")
    segments, _ = model.transcribe(str(audio), word_timestamps=True, hotwords=hotwords)
    return [
        {"start": w.start, "end": w.end, "word": w.word}
        for s in segments
        for w in (s.words or [])
    ]


def flat_words(name: str) -> list[dict]:
    with gzip.open(EVAL / "transcripts" / f"{name}.json.gz") as f:
        return [w for s in json.load(f) for w in s.get("words", [])]


def span_times(words: list[dict], ranges: list[list[int]]) -> list[tuple[float, float]]:
    return [
        (words[a]["start"], words[min(b, len(words) - 1)]["end"]) for a, b in ranges
    ]


def text_in(words: list[dict], start: float, end: float) -> list[str]:
    mid = lambda w: (w["start"] + w["end"]) / 2  # noqa: E731
    return [
        w["word"].strip().lower().strip(".,!?;:\"'")
        for w in words
        if start <= mid(w) <= end
    ]


def compare(plain: list[dict], hinted: list[dict], spans) -> dict:
    a = [t for s, e in spans for t in text_in(plain, s, e)]
    b = [t for s, e in spans for t in text_in(hinted, s, e)]
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    changes = [
        (" ".join(a[i1:i2]), " ".join(b[j1:j2]))
        for op, i1, i2, j1, j2 in sm.get_opcodes()
        if op != "equal"
    ]
    return {
        "words_plain": len(a),
        "words_hinted": len(b),
        "similarity": round(sm.ratio(), 4),
        "changes": changes,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=Path.home() / "Developer/podwash/data")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "name-hints")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    cases = json.loads((EVAL / "cases.json").read_text())
    report = {}
    for name, (audio, feed, title) in SOURCES.items():
        t, d = episode_notes(args.data / feed, title)
        hints = name_hints(t, d)
        runs = {}
        for label, hw in (("plain", None), ("hinted", hints)):
            cache = args.out / f"{name}-{label}.json"
            if not cache.exists():
                t0 = time.monotonic()
                cache.write_text(json.dumps(transcribe(args.data / audio, hw)))
                print(f"{name} {label}: {time.monotonic() - t0:.0f}s", flush=True)
            runs[label] = json.loads(cache.read_text())
        ref = flat_words(name)
        remove = [
            r for c in cases if c["transcript"] == name for r in c["remove_ranges"]
        ]
        keep = [
            r
            for c in cases
            if c["transcript"] == name
            for r in c.get("keep_ranges", [])
        ]
        report[name] = {
            "hints": hints,
            "remove": compare(runs["plain"], runs["hinted"], span_times(ref, remove)),
            "keep": compare(runs["plain"], runs["hinted"], span_times(ref, keep)),
            "whole": compare(runs["plain"], runs["hinted"], [(0, 1e9)]),
        }
    (args.out / "report.json").write_text(json.dumps(report, indent=1))
    for name, r in report.items():
        print(name, {k: r[k]["similarity"] for k in ("remove", "keep", "whole")})


if __name__ == "__main__":
    main()
