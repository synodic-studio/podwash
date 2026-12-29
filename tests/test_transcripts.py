"""Cleaned transcripts: timeline shift, upload, serving and feed links."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from src import transcripts
from src.api.app import create_app
from src.config import Settings
from src.database import queries
from src.database.models import Episode, EpisodeStatus, Feed
from src.feeds.generator import generate_feed_xml
from src.worker import loop
from src.worker.client import Job

TOKEN = "wt"


def _seg(start, end, words):
    return {
        "start": start,
        "end": end,
        "text": " ".join(w for _, _, w in words),
        "words": [{"start": s, "end": e, "word": f" {w}"} for s, e, w in words],
    }


def test_clean_transcript_drops_cut_words_and_shifts_times():
    segments = [
        _seg(0.0, 4.0, [(0.0, 1.0, "hello"), (1.0, 2.0, "there")]),
        _seg(10.0, 20.0, [(10.0, 12.0, "buy"), (12.0, 14.0, "mattress")]),
        _seg(30.0, 33.0, [(30.0, 31.0, "back"), (31.0, 33.0, "again")]),
    ]
    # Ad audio 5..25 was cut, so 30s in the source plays at 10s.
    cleaned = transcripts.clean_transcript(segments, [(0.0, 5.0), (25.0, 60.0)])
    assert [s["text"] for s in cleaned] == ["hello there", "back again"]
    assert cleaned[1]["start"] == pytest.approx(10.0)
    assert cleaned[1]["end"] == pytest.approx(13.0)
    assert "mattress" not in json.dumps(cleaned)


def test_clean_transcript_splits_segment_straddling_cut():
    segments = [_seg(3.0, 8.0, [(3.0, 4.0, "keep"), (6.0, 7.0, "sponsor")])]
    cleaned = transcripts.clean_transcript(segments, [(0.0, 5.0), (9.0, 20.0)])
    assert cleaned == [{"start": 3.0, "end": 4.0, "text": "keep"}]


def test_clean_transcript_identity_for_uncut_audio():
    segments = [{"start": 1.0, "end": 2.0, "text": "plain", "words": []}]
    cleaned = transcripts.clean_transcript(segments, [(0.0, float("inf"))])
    assert cleaned == [{"start": 1.0, "end": 2.0, "text": "plain"}]


def test_correct_names_respells_mid_sentence_names_from_show_notes():
    segments = [
        {"start": 0.0, "end": 2.0, "text": "My guest today is Meghan O'Giblin."},
        {"start": 2.0, "end": 4.0, "text": "O'Giblin's book is great."},
        {
            "start": 4.0,
            "end": 6.0,
            "text": "I asked O'Giblin's editor, and Meghan agreed.",
        },
    ]
    notes = "Meghan O'Gieblyn joins us. O'Gieblyn writes about machines."
    fixed = transcripts.correct_names(segments, "God, Human, Animal, Machine", notes)
    assert fixed[0]["text"] == "My guest today is Meghan O'Gieblyn."
    # Sentence openers are left alone: they may be ordinary words.
    assert fixed[1]["text"] == "O'Giblin's book is great."
    assert fixed[2]["text"] == "I asked O'Gieblyn's editor, and Meghan agreed."
    assert fixed[0]["start"] == 0.0 and fixed[2]["end"] == 6.0


def test_correct_names_leaves_common_words_and_unrelated_names():
    segments = [
        {"start": 0.0, "end": 2.0, "text": "Then Brisk weather hit Denver."},
        {"start": 2.0, "end": 4.0, "text": "she said the brick wall fell."},
    ]
    notes = "Danielle Brick talks to Danielle Brick about Boulder."
    fixed = transcripts.correct_names(segments, "Walls", notes)
    assert [s["text"] for s in fixed] == [s["text"] for s in segments]


def test_correct_names_matches_whole_names_only():
    segments = [
        {
            "start": 0.0,
            "end": 2.0,
            "text": "Music by Brandy Carlyle, checking by Michel Harris.",
        }
    ]
    notes = "Brandi Carlile sings. Translation by Stephen Mitchell."
    fixed = transcripts.correct_names(segments, "Tao", notes)
    assert fixed[0]["text"] == "Music by Brandi Carlile, checking by Michel Harris."


def test_correct_names_without_names_is_identity():
    segments = [{"start": 0.0, "end": 1.0, "text": "hello there"}]
    assert transcripts.correct_names(segments, "episode", None) == segments


def test_renderers():
    segs = [
        {"start": 0.0, "end": 1.5, "text": "One."},
        {"start": 1.6, "end": 3.0, "text": "Two."},
        {"start": 3700.0, "end": 3702.0, "text": "<late>"},
    ]
    txt = transcripts.render_txt("Title", segs)
    assert "[0:00] One. Two." in txt
    assert "[1:01:40] <late>" in txt
    vtt = transcripts.render_vtt(segs)
    assert vtt.startswith("WEBVTT")
    assert "01:01:40.000 --> 01:01:42.000" in vtt
    page = transcripts.render_html("T & co", segs)
    assert 'content="noindex, nofollow"' in page
    assert "&lt;late&gt;" in page
    assert "T &amp; co" in page


@pytest.fixture
def app(tmp_path):
    s = Settings()
    s.data_dir = str(tmp_path)
    s.worker.token = TOKEN
    return create_app(s)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _pending(conn):
    feed_id = queries.upsert_feed(
        conn, Feed(name="show", source_url="http://x", slug="x")
    )
    cur = conn.execute(
        """INSERT INTO episodes (feed_id, guid, title, source_audio_url, status)
        VALUES (?, 'g', 'Ep', 'http://a', 'pending')""",
        (feed_id,),
    )
    conn.commit()
    return cur.lastrowid


def _upload(client, ep_id, transcript: bytes | None):
    claim = client.get(
        "/api/jobs/next",
        headers={"Authorization": f"Bearer {TOKEN}", "X-Worker-Id": "w"},
    ).json()
    files = {"audio": ("p.mp3", b"mp3", "audio/mpeg")}
    if transcript is not None:
        files["transcript"] = ("t.json", transcript, "application/json")
    return client.post(
        f"/api/jobs/{ep_id}/result",
        files=files,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "X-Worker-Id": "w",
            "X-Claim-Token": claim["claim_token"],
        },
    )


def test_upload_stores_and_serves_transcript(app, client):
    conn = app.state.db
    ep_id = _pending(conn)
    body = json.dumps([{"start": 0.0, "end": 2.0, "text": "Hello world"}]).encode()
    assert _upload(client, ep_id, body).status_code == 200
    token = queries.get_episode_by_id(conn, ep_id).transcript_token
    assert token

    for suffix, needle in (
        ("", "<h1>Ep</h1>"),
        (".txt", "Hello world"),
        (".vtt", "WEBVTT"),
    ):
        r = client.get(f"/transcripts/{token}{suffix}")
        assert r.status_code == 200
        assert needle in r.text
        assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert client.get("/transcripts/nope.txt").status_code == 404

    # Retention clears the audio token, not the transcript.
    conn.execute(
        "UPDATE episodes SET clean_token = NULL, status = 'pending' WHERE id = ?",
        (ep_id,),
    )
    conn.commit()
    assert client.get(f"/transcripts/{token}.txt").status_code == 200

    # Reprocessing keeps the link and shows the new text.
    body2 = json.dumps([{"start": 0.0, "end": 2.0, "text": "Second pass"}]).encode()
    assert _upload(client, ep_id, body2).status_code == 200
    assert queries.get_episode_by_id(conn, ep_id).transcript_token == token
    assert "Second pass" in client.get(f"/transcripts/{token}.txt").text


def test_bad_transcript_does_not_fail_completion(app, client):
    conn = app.state.db
    ep_id = _pending(conn)
    assert _upload(client, ep_id, b"{not json").status_code == 200
    ep = queries.get_episode_by_id(conn, ep_id)
    assert ep.status == EpisodeStatus.COMPLETED
    assert ep.transcript_token is None


def test_feed_links_transcript_without_changing_guid():
    feed = Feed(id=1, name="show", source_url="http://x", slug="x")
    ep = Episode(
        id=2,
        feed_id=1,
        guid="g",
        title="Ep",
        source_audio_url="http://a",
        description="<p>Notes</p>",
        status=EpisodeStatus.COMPLETED,
        clean_token="c",
        publication_guid="pub",
        transcript_token="tok",
    )
    xml = generate_feed_xml(feed, [ep], "https://p.example")
    assert "&lt;p&gt;Notes&lt;/p&gt;&lt;p&gt;&lt;a href=" in xml
    assert "https://p.example/transcripts/tok" in xml
    assert (
        '<podcast:transcript url="https://p.example/transcripts/tok.vtt" type="text/vtt"/>'
        in xml
    )
    assert '<guid isPermaLink="false">pub</guid>' in xml

    plain = ep.model_copy(update={"description": "Notes"})
    assert (
        "Notes\n\nTranscript: https://p.example/transcripts/tok"
        in generate_feed_xml(feed, [plain], "https://p.example")
    )
    bare = ep.model_copy(update={"transcript_token": None})
    assert "transcripts" not in generate_feed_xml(feed, [bare], "https://p.example")


def _job():
    return Job(
        episode_id=1,
        feed_id=1,
        guid="g",
        title="Ep",
        source_audio_url="https://example.com/a.mp3",
        duration_seconds=60,
        claim_token="ct",
    )


def _stub_pipeline(monkeypatch, tmp_path):
    async def download(url, path):
        path.write_bytes(b"x")

    async def transcribe(src, out, **kw):
        out.write_text(
            json.dumps([{"start": 0.0, "end": 1.0, "text": "hi", "words": []}])
        )

    async def classify(segments, **kw):
        return [], "[]", None

    async def cut(src, dst, ads, *, keep_segments_out, **kw):
        dst.write_bytes(b"mp3")
        keep_segments_out[:] = [(0.0, float("inf"))]

    monkeypatch.setattr(loop, "download_episode", download)
    monkeypatch.setattr(loop, "transcribe_episode", transcribe)
    monkeypatch.setattr(loop, "classify_ads", classify)
    monkeypatch.setattr(loop, "cut_ads", cut)


def test_worker_sends_transcript(monkeypatch, tmp_path):
    _stub_pipeline(monkeypatch, tmp_path)
    client = MagicMock()
    asyncio.run(loop._process_and_upload(client, _job(), Settings(), tmp_path))
    sent = client.submit_result.call_args.kwargs["transcript_json"]
    assert json.loads(sent) == [{"start": 0.0, "end": 1.0, "text": "hi"}]


def test_worker_retries_audio_alone_when_transcript_upload_fails(monkeypatch, tmp_path):
    _stub_pipeline(monkeypatch, tmp_path)
    client = MagicMock()
    err = httpx.HTTPStatusError(
        "boom", request=httpx.Request("POST", "http://s"), response=httpx.Response(500)
    )
    client.submit_result.side_effect = [err, {"status": "completed"}]
    asyncio.run(loop._process_and_upload(client, _job(), Settings(), tmp_path))
    assert client.submit_result.call_count == 2
    assert "transcript_json" not in client.submit_result.call_args.kwargs


def test_worker_completes_when_cleaning_breaks(monkeypatch, tmp_path):
    _stub_pipeline(monkeypatch, tmp_path)

    def broken(*a, **kw):
        raise ValueError("bad")

    monkeypatch.setattr(loop, "clean_transcript", broken)
    client = MagicMock()
    asyncio.run(loop._process_and_upload(client, _job(), Settings(), tmp_path))
    assert client.submit_result.call_args.kwargs["transcript_json"] is None
