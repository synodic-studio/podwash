"""Editor: ffmpeg/ffprobe error and output-validity checks."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from src.pipeline import editor


def test_compute_keep_segments_bounds_and_overlaps():
    keep = editor._compute_keep_segments([(10, 20), (50, 60)], duration=100.0)
    assert keep == [(0.0, 10.0), (20.0, 50.0), (60.0, 100.0)]


def test_compute_keep_segments_merges_overlapping_cuts():
    # Snapping can push two cuts into each other; the union must be removed once.
    keep = editor._compute_keep_segments([(10, 55), (50, 60)], duration=100.0)
    assert keep == [(0.0, 10.0), (60.0, 100.0)]


def test_compute_keep_segments_drops_tiny_remnants():
    keep = editor._compute_keep_segments([(0, 99.95)], duration=100.0)
    # leftover < 0.1s should be discarded
    assert keep == []


# --- speech interval extraction -------------------------------------------


def _spoken(*spans):
    """Build a transcript with word-level timings for the given spans."""
    return [
        {
            "start": s,
            "end": e,
            "text": "words",
            "words": [{"start": s, "end": e, "word": "w"}],
        }
        for s, e in spans
    ]


def test_speech_intervals_absent_transcript_is_empty():
    assert editor._speech_intervals(None) == []
    assert editor._speech_intervals([]) == []


def test_speech_intervals_retains_boundaries_and_sorts():
    assert editor._speech_intervals(_spoken((10, 12), (0, 5), (4, 8))) == [
        (0.0, 5.0),
        (4.0, 8.0),
        (10.0, 12.0),
    ]


def test_speech_intervals_falls_back_to_segment_span_without_words():
    segs = [{"start": 3.0, "end": 9.0, "text": "no word timings", "words": []}]
    assert editor._speech_intervals(segs) == [(3.0, 9.0)]


def test_speech_intervals_skips_words_missing_timestamps():
    segs = [
        {
            "start": 1.0,
            "end": 4.0,
            "text": "partial",
            "words": [
                {"start": None, "end": 2.0, "word": "a"},
                {"start": 2.0, "end": 4.0, "word": "b"},
            ],
        }
    ]
    assert editor._speech_intervals(segs) == [(2.0, 4.0)]


# --- dead-space snapping ---------------------------------------------------


def test_no_transcript_falls_back_to_plain_padding():
    # No speech map at all: behave exactly like the pre-snapping editor.
    ranges = editor._resolve_cut_ranges(
        [{"start": 50, "end": 60}], speech=[], duration=100.0, padding=0.5
    )
    assert ranges == [(49.5, 60.5)]


def test_boundary_inside_speech_does_not_expand():
    # Ad runs 50-60 with words straddling both boundaries: no gap to cut in.
    speech = [(48.0, 52.0), (58.0, 62.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 50, "end": 60}], speech, duration=100.0, padding=0.5
    )
    assert ranges == [(50, 60)]


def test_padding_never_clips_neighboring_words():
    # Whisper lines sit 0.2s apart; a blind 0.5s pad would eat 0.3s of the
    # adjacent words. The cut must stop on the word edges instead.
    speech = [(40.0, 49.8), (50.0, 60.0), (60.2, 70.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 50, "end": 60}], speech, duration=100.0, padding=0.5
    )
    assert ranges == [(49.8, 60.2)]


def test_outro_music_before_post_roll_is_absorbed():
    # Content ends at 1290, music until the post-roll ad's first word at 1328.
    speech = [(1200.0, 1290.0), (1328.0, 1371.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 1328, "end": 1371}], speech, duration=1400.0, padding=0.5
    )
    # Cut starts at the last real word, not 0.5s before the ad — and no
    # padding is applied there, so the final word survives intact.
    assert ranges == [(1290.0, 1400.0)]


def test_trailing_dead_space_absorbed_up_to_next_speech():
    speech = [(100.0, 200.0), (260.0, 300.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 205, "end": 240}], speech, duration=400.0, padding=0.5
    )
    assert ranges == [(200.0, 260.0)]


def test_short_and_long_gaps_use_the_same_rule():
    # A 0.2s pause and a 30s music bed are both just "gap": cut on the word
    # edge either way. No threshold to tune, no cliff between the two.
    speech = [(40.0, 49.8), (50.0, 60.0), (90.0, 95.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 50, "end": 60}], speech, duration=100.0, padding=0.5
    )
    assert ranges == [(49.8, 90.0)]


def test_pre_roll_absorbs_leading_audio_to_zero():
    # No speech before the pre-roll: intro theme music goes with it.
    speech = [(12.0, 40.0), (50.0, 90.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 12, "end": 40}], speech, duration=100.0, padding=0.5
    )
    assert ranges == [(0.0, 50.0)]


def test_ad_at_end_of_file_absorbs_trailing_audio():
    speech = [(10.0, 80.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 60, "end": 80}], speech, duration=100.0, padding=0.5
    )
    assert ranges == [(60, 100.0)]


def test_two_ads_split_by_dead_space_close_the_gap():
    # Credits 1292-1308, silence, post-roll 1328-1371 — the 20s between goes.
    speech = [(1000.0, 1292.0), (1292.0, 1308.0), (1328.0, 1371.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 1292, "end": 1308}, {"start": 1328, "end": 1371}],
        speech,
        duration=1400.0,
        padding=0.5,
    )
    keep = editor._compute_keep_segments(ranges, duration=1400.0)
    # Nothing survives after the last content word: credits, the 20s of dead
    # space, and the post-roll all collapse into one cut running to EOF.
    # Touching content and credit words retain their shared boundary.
    assert keep == [(0.0, 1292.0)]


def test_boundary_rounded_to_one_decimal_still_snaps():
    # The classifier prompt renders timestamps as "%.1f", so a word ending at
    # 27.14 is reported as 27.1. That 0.04s shortfall must not read as
    # "boundary is mid-word" and block absorbing the theme music that follows.
    speech = [(0.0, 27.14), (43.3, 60.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 0.0, "end": 27.1}], speech, duration=240.0, padding=0.5
    )
    assert ranges == [(0.0, 43.3)]


def test_word_genuinely_spanning_boundary_is_not_snapped():
    # A long word from 45 to 70 really does straddle a boundary at 60; that is
    # beyond any rounding artifact, so keep the requested boundary.
    speech = [(45.0, 70.0), (80.0, 90.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 50, "end": 60}], speech, duration=100.0, padding=0.5
    )
    assert ranges == [(50, 60)]


def test_extension_is_capped_by_max_dead_space():
    # A pathological transcript (one word at t=0) must not gut the whole file.
    speech = [(0.0, 1.0)]
    ranges = editor._resolve_cut_ranges(
        [{"start": 5000, "end": 5010}],
        speech,
        duration=9000.0,
        padding=0.5,
    )
    assert ranges == [
        (5000.0 - editor._MAX_DEAD_SPACE_EXTEND, 5010.0 + editor._MAX_DEAD_SPACE_EXTEND)
    ]


class _FakeProc:
    def __init__(self, returncode, stdout=b"", stderr=b""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


@pytest.mark.asyncio
async def test_get_duration_raises_on_nonzero_returncode(monkeypatch):
    async def _exec(*args, **kw):
        return _FakeProc(1, b"", b"corrupt")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    with pytest.raises(RuntimeError, match="ffprobe failed"):
        await editor._get_duration(Path("x.mp3"))


@pytest.mark.asyncio
async def test_get_duration_raises_on_empty_output(monkeypatch):
    async def _exec(*args, **kw):
        return _FakeProc(0, b"", b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    with pytest.raises(RuntimeError, match="empty duration"):
        await editor._get_duration(Path("x.mp3"))


@pytest.mark.asyncio
async def test_get_duration_raises_on_nonpositive(monkeypatch):
    async def _exec(*args, **kw):
        return _FakeProc(0, b"0\n", b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    with pytest.raises(RuntimeError, match="non-positive"):
        await editor._get_duration(Path("x.mp3"))


@pytest.mark.asyncio
async def test_no_ad_copy_raises_on_ffmpeg_failure(monkeypatch, tmp_path):
    async def _exec(*args, **kw):
        return _FakeProc(1, b"", b"explode")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    with pytest.raises(RuntimeError, match="ffmpeg copy failed"):
        await editor.cut_ads(tmp_path / "in.mp3", tmp_path / "out.mp3", ad_segments=[])


@pytest.mark.asyncio
async def test_no_ad_copy_raises_on_empty_output(monkeypatch, tmp_path):
    out = tmp_path / "out.mp3"

    async def _exec(*args, **kw):
        # Simulate ffmpeg "success" but produce a zero-byte file.
        out.write_bytes(b"")
        return _FakeProc(0, b"", b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    with pytest.raises(RuntimeError, match="empty output"):
        await editor.cut_ads(tmp_path / "in.mp3", out, ad_segments=[])


@pytest.mark.asyncio
async def test_segment_past_end_of_audio_is_reported(monkeypatch, tmp_path, capsys):
    # Whisper timestamp drift can push trailing segments past the true end of
    # the audio. They cannot be cut, but the operator must not be left
    # believing the ad was removed.
    out = tmp_path / "out.mp3"

    async def _exec(*args, **kw):
        out.write_bytes(b"x")
        return _FakeProc(0, b"100.0\n", b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    await editor.cut_ads(
        tmp_path / "in.mp3",
        out,
        [{"start": 150.0, "end": 180.0, "type": "post_roll", "reason": "White Claw"}],
    )
    captured = capsys.readouterr().out
    assert "starts past end of audio" in captured
    assert "150.0-180.0s" in captured


@pytest.mark.parametrize("offset", [0, -0.02, 0.03])
def test_touching_words_preserved_with_exact_or_rounded_ad_edges(offset):
    speech = editor._speech_intervals(
        _spoken((0, 1), (1, 1.2), (1.2, 1.8), (1.8, 2), (2, 3))
    )
    assert editor._resolve_cut_ranges(
        [{"start": 1 + offset, "end": 2 + offset}], speech, 3, 0.5
    ) == [(1, 2)]


def test_short_neighbor_after_whisperx_ad_is_not_skipped():
    speech = editor._speech_intervals(
        _spoken((3.5, 4.542), (4.622, 4.763), (4.823, 5.2))
    )
    assert (
        editor._resolve_cut_ranges([{"start": 3.5, "end": 4.542}], speech, 6, 0.5)[0][1]
        <= 4.622
    )


def test_imprecise_boundary_inside_word_does_not_expand_into_more_speech():
    assert editor._resolve_cut_ranges(
        [{"start": 1.4, "end": 2.6}], [(0, 2), (2, 4)], 4, 0.5
    ) == [(1.4, 2.6)]


@pytest.mark.asyncio
async def test_gap_verification_preserves_untranscribed_conversation(monkeypatch):
    # Journal: Whisper resumes at 168.70, but actual speech resumes at 152.22.
    # Veto the entire extension rather than trusting VAD for a word-level cut.
    monkeypatch.setattr(editor, "_gap_speech", lambda path, a, b, d: [(a + 1.5, b)])
    cuts = await editor._verify_gap_extensions(
        Path("source.mp3"), [(63.58, 150.72)], [(53.28, 168.70)], 200
    )
    assert cuts == [(63.58, 150.72)]


@pytest.mark.asyncio
async def test_gap_verification_still_removes_verified_dead_space(monkeypatch):
    monkeypatch.setattr(editor, "_gap_speech", lambda *args: [])
    assert await editor._verify_gap_extensions(
        Path("source.mp3"), [(40, 60)], [(30, 80)], 100
    ) == [(30, 80)]


@pytest.mark.asyncio
async def test_gap_detector_failure_preserves_audio(monkeypatch):
    def unavailable(*args):
        raise ImportError("optional worker dependency missing")

    monkeypatch.setattr(editor, "_gap_speech", unavailable)
    assert await editor._verify_gap_extensions(
        Path("source.mp3"), [(40, 60)], [(30, 80)], 100
    ) == [(40, 60)]


@pytest.mark.asyncio
async def test_gap_verification_does_not_shrink_the_classified_ad(monkeypatch):
    def should_not_run(*args):
        raise AssertionError("No extension to inspect")

    monkeypatch.setattr(editor, "_gap_speech", should_not_run)
    assert await editor._verify_gap_extensions(
        Path("source.mp3"), [(40, 60)], [(40, 60)], 100
    ) == [(40, 60)]


# --- ad dressing between cuts ----------------------------------------------


def _no_inner_speech(a, b):
    return False


@pytest.mark.asyncio
async def test_music_between_two_cuts_is_removed():
    # Journal: break hand-off, 15s of break music, then the sponsor read.
    speech = [(700, 718.3), (720.18, 723.7), (738.72, 761.28), (770, 800)]
    assert await editor._absorb_dressing(
        [(720.18, 723.7), (738.72, 761.28)], speech, 900, _no_inner_speech
    ) == [(720.18, 761.28)]


@pytest.mark.asyncio
async def test_word_length_scraps_between_post_rolls_and_at_file_end_are_removed():
    # Journal tail: 3s stubs between credits and two post-rolls, then a 2.6s
    # "Restrictions apply." Whisper never transcribed before the file ends.
    speech = [
        (1100, 1186.64),
        (1200.38, 1216.96),
        (1220.26, 1248.92),
        (1252.08, 1277.8),
    ]
    cuts = [(1186.64, 1216.96), (1220.26, 1248.92), (1252.08, 1277.8)]
    assert await editor._absorb_dressing(cuts, speech, 1280.37, lambda a, b: True) == [
        (1186.64, 1280.37)
    ]


@pytest.mark.asyncio
async def test_untranscribed_conversation_between_cuts_is_kept():
    cuts = [(100, 110), (125, 135)]
    assert await editor._absorb_dressing(cuts, [], 200, lambda a, b: True) == cuts


@pytest.mark.asyncio
async def test_short_untranscribed_blip_between_ads_is_removed():
    # Journal: a 0.7s sung audio logo between two post-rolls reads as speech.
    cuts = [(1220.26, 1248.92), (1252.08, 1277.8)]
    assert await editor._absorb_dressing(cuts, [], 1300, lambda a, b: True) == [
        (1220.26, 1277.8)
    ]


@pytest.mark.asyncio
async def test_dressing_check_failure_keeps_gap():
    def unavailable(a, b):
        raise ImportError("optional worker dependency missing")

    cuts = [(100, 110), (125, 135)]
    assert await editor._absorb_dressing(cuts, [], 200, unavailable) == cuts


@pytest.mark.asyncio
async def test_content_between_cuts_is_kept():
    speech = [(100, 110), (130, 135), (140, 150)]
    cuts = [(100, 110), (140, 150)]
    assert await editor._absorb_dressing(cuts, speech, 200, _no_inner_speech) == cuts


@pytest.mark.asyncio
async def test_long_untranscribed_stretch_between_cuts_is_kept():
    cuts = [(0, 10), (60, 70)]
    assert await editor._absorb_dressing(cuts, [], 200, _no_inner_speech) == cuts


@pytest.mark.asyncio
async def test_spill_from_neighboring_words_does_not_veto_extension(monkeypatch):
    # Journal: VAD runs 0.3s past "...future with AI." into the break music and
    # 0.37s past the ad's last word. Cut past the content spill, keep the rest.
    spans = {"start": [(29.7, 30.3)], "end": [(59.6, 60.37)]}
    monkeypatch.setattr(
        editor,
        "_gap_speech",
        lambda path, a, b, d: spans["start" if a == 30 else "end"],
    )
    assert await editor._verify_gap_extensions(
        Path("source.mp3"), [(40, 60)], [(30, 80)], 100
    ) == [(30.3, 80)]
