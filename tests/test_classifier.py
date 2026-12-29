"""Deterministic guardrails for ad classification."""

from __future__ import annotations

import json

import pytest

from src.pipeline import classifier
from src.pipeline.classifier import _detect_obvious_ad_segments


def test_detects_brought_to_you_by_preroll_ad():
    segments = [
        {
            "start": 87.9,
            "end": 91.6,
            "text": "Coming up on the show, Franklin Leonard on Hollywood.",
        },
        {
            "start": 100.2,
            "end": 102.9,
            "text": "This message is brought to you by Mariner.",
        },
        {
            "start": 102.9,
            "end": 108.9,
            "text": "You've built your book. You've built your reputation.",
        },
        {
            "start": 120.5,
            "end": 128.2,
            "text": "Take the next step in your career at joinmariner.com.",
        },
        {
            "start": 137.0,
            "end": 142.0,
            "text": "It is so much more fun recording this podcast here.",
        },
    ]

    ads = _detect_obvious_ad_segments(segments)

    assert ads == [
        {
            "start": 100.2,
            "end": 128.2,
            "type": "pre_roll",
            "confidence": 0.99,
            "sponsor": "unknown",
            "reason": "Obvious sponsor message matched deterministic ad phrase",
        }
    ]


def test_obvious_ad_detector_does_not_flag_editorial_mentions():
    segments = [
        {
            "start": 10.0,
            "end": 20.0,
            "text": "Today's story is about Uber's safety policies.",
        },
        {"start": 20.0, "end": 30.0, "text": "The company says its app has changed."},
    ]

    assert _detect_obvious_ad_segments(segments) == []


class _StubAnthropic:
    """Records the rendered prompt and replays a canned classification."""

    last_prompt: str | None = None

    def __init__(self, api_key):
        self.messages = self

    def create(self, model, max_tokens, messages):
        type(self).last_prompt = messages[0]["content"]
        body = json.dumps(
            {
                "summary": "1 ad",
                "ad_segments": [
                    {
                        "start": 100.2,
                        "end": 128.2,
                        "confidence": 0.95,
                        "type": "pre_roll",
                    },
                    {
                        "start": 200.0,
                        "end": 210.0,
                        "confidence": 0.10,
                        "type": "mid_roll",
                    },
                ],
            }
        )
        return type("R", (), {"content": [type("C", (), {"text": body})()]})()


@pytest.mark.asyncio
async def test_classify_ads_takes_parsed_segments_and_filters_by_confidence(
    monkeypatch,
):
    """The worker parses the transcript once and hands the segments in."""
    monkeypatch.setattr(classifier, "Anthropic", _StubAnthropic)
    segments = [
        {
            "start": 100.2,
            "end": 102.9,
            "text": "This message is brought to you by Mariner.",
        },
        {
            "start": 120.5,
            "end": 128.2,
            "text": "Take the next step at joinmariner.com.",
        },
        {"start": 200.0, "end": 210.0, "text": "Some ordinary discussion."},
    ]

    filtered, raw_json, log = await classifier.classify_ads(
        segments, api_key="k", confidence_threshold=0.7
    )

    # Transcript reached the prompt at one decimal place — _SNAP_TOLERANCE in
    # the editor is sized against exactly this rendering.
    assert "[100.2s - 102.9s] This message is brought to you by Mariner." in (
        _StubAnthropic.last_prompt
    )
    # The 0.10-confidence segment is dropped; the sponsor read survives.
    assert [(s["start"], s["end"]) for s in filtered] == [(100.2, 128.2)]
    assert json.loads(raw_json)["summary"] == "1 ad"
    assert log.stage == "classify" and log.status == "success"


class _StubResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _stub_httpx(monkeypatch, payload, captured=None):
    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None, headers=None):
            if captured is not None:
                captured["url"] = url
                captured["body"] = json
            return _StubResponse(payload)

    monkeypatch.setattr(classifier.httpx, "Client", _Client)


@pytest.mark.asyncio
async def test_openai_backend_disables_reasoning_and_parses(monkeypatch):
    """A reasoning model must be told not to think, or it emits no answer."""
    captured = {}
    body = json.dumps(
        {
            "summary": "1",
            "ad_segments": [
                {"start": 5.2, "end": 33.7, "confidence": 0.99, "type": "pre_roll"}
            ],
        }
    )
    _stub_httpx(
        monkeypatch,
        {"choices": [{"message": {"content": body}, "finish_reason": "stop"}]},
        captured,
    )

    filtered, _, log = await classifier.classify_ads(
        [{"start": 5.2, "end": 33.7, "text": "sponsor read"}],
        api_key="",
        backend="litellm",
        base_url="http://localhost:4000/v1",
        model="dsf",
    )

    assert captured["url"] == "http://localhost:4000/v1/chat/completions"
    assert captured["body"]["thinking"] == {"type": "disabled"}
    assert [(s["start"], s["end"]) for s in filtered] == [(5.2, 33.7)]
    assert log.status == "success"


@pytest.mark.asyncio
async def test_openai_backend_raises_on_empty_content(monkeypatch):
    """Budget exhausted by reasoning yields empty content -- fail loudly."""
    _stub_httpx(
        monkeypatch,
        {
            "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 4096},
        },
    )

    with pytest.raises(RuntimeError, match="empty content"):
        await classifier.classify_ads(
            [{"start": 0.0, "end": 1.0, "text": "hi"}],
            api_key="",
            backend="litellm",
            base_url="http://localhost:4000/v1",
            model="dsf",
        )


def test_detects_support_comes_from_sponsor_opener():
    """The other standard opener, which names the show mid-phrase."""
    segments = [
        {
            "start": 0.7,
            "end": 4.0,
            "text": "Support for The Daily comes from Instagram.",
        },
        {
            "start": 4.0,
            "end": 12.0,
            "text": "Instagram teen accounts have built-in protections.",
        },
        {
            "start": 12.0,
            "end": 29.9,
            "text": "Learn more at instagram.com/teenaccounts.",
        },
        {
            "start": 31.7,
            "end": 35.0,
            "text": "From New York Times, I'm Michael Barbaro.",
        },
    ]

    ads = _detect_obvious_ad_segments(segments)

    assert len(ads) == 1
    # Spans the whole read, not just the opening line -- the short-segment
    # failure this guards against cut 2.3s where 29s of ad existed.
    assert ads[0]["start"] == 0.7
    assert ads[0]["end"] == 29.9
    assert ads[0]["type"] == "pre_roll"


def test_support_pattern_does_not_match_editorial_speech():
    segments = [
        {
            "start": 10.0,
            "end": 20.0,
            "text": "Support for the bill comes from both parties.",
        },
        {
            "start": 20.0,
            "end": 30.0,
            "text": "Most of the funding comes from federal grants.",
        },
    ]
    assert _detect_obvious_ad_segments(segments) == []


def test_short_model_segment_is_widened_by_the_guardrail():
    """A correctly-identified ad given a 2s span gets fixed on merge."""
    model = [
        {
            "start": 0.7,
            "end": 3.0,
            "confidence": 0.95,
            "type": "pre_roll",
            "reason": "Instagram ad read",
        }
    ]
    guardrail = [
        {
            "start": 0.7,
            "end": 29.9,
            "confidence": 0.99,
            "type": "pre_roll",
            "reason": "deterministic",
        }
    ]

    merged = classifier._merge_ad_segments(model, guardrail)

    assert len(merged) == 1
    assert (merged[0]["start"], merged[0]["end"]) == (0.7, 29.9)


def _timed(start, text, step=0.4):
    words, t = [], start
    for token in text.split():
        words.append({"start": t, "end": t + step, "word": f" {token}"})
        t += step
    return {"start": start, "end": t, "text": f" {text}", "words": words}


def test_break_handoff_before_ad_is_attached():
    # Journal: the hand-off is followed by 15s of music, then the ad.
    segments = [
        _timed(
            714.0, "So they take their midterms. Do you know what happens in November?"
        ),
        _timed(720.0, "That was close. What happened in November is after the break."),
        _timed(738.7, "Now for a quick message from Anthropic."),
    ]
    ads = classifier._attach_break_transitions(
        [{"start": 738.7, "end": 761.3, "reason": "ad"}], segments
    )
    assert ads[0]["start"] == pytest.approx(721.2)


def test_welcome_back_after_ad_is_attached_without_following_content():
    segments = [
        _timed(100.0, "Visit example.com today."),
        _timed(112.0, "Welcome back. Today we talk to a farmer."),
    ]
    ads = classifier._attach_break_transitions(
        [{"start": 90.0, "end": 101.2, "reason": "ad"}], segments
    )
    assert ads[0]["end"] == pytest.approx(112.8)


def test_transition_phrase_separated_from_ad_by_speech_is_ignored():
    segments = [
        _timed(10.0, "We'll be right back."),
        _timed(12.0, "Actually one more thing about the vote."),
        _timed(20.0, "This episode is brought to you by Acme."),
    ]
    ads = classifier._attach_break_transitions(
        [{"start": 20.0, "end": 30.0, "reason": "ad"}], segments
    )
    assert ads[0]["start"] == 20.0


def test_handoff_followed_by_more_sentences_is_not_attached():
    segments = [
        _timed(10.0, "More after the break on the vote. First, the senator said no."),
        _timed(40.0, "This episode is brought to you by Acme."),
    ]
    ads = classifier._attach_break_transitions(
        [{"start": 40.0, "end": 50.0, "reason": "ad"}], segments
    )
    assert ads[0]["start"] == 40.0


def test_return_line_after_content_sentence_is_not_attached():
    segments = [
        _timed(60.0, "The senator said no. And we're back with more."),
    ]
    ads = classifier._attach_break_transitions(
        [{"start": 40.0, "end": 50.0, "reason": "ad"}], segments
    )
    assert ads[0]["end"] == 50.0
