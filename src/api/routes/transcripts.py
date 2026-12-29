"""Cleaned transcript pages at unguessable addresses.

For the listener's own use: never listed anywhere, and marked noindex. The
``.txt`` and ``.vtt`` routes are registered before the bare page because the
bare ``{token}`` parameter would otherwise swallow the extension.
"""

import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from src import transcripts
from src.database import queries

router = APIRouter()

_NOINDEX = {
    "X-Robots-Tag": "noindex, nofollow",
    "Cache-Control": "private, max-age=3600",
}


def _load(request: Request, token: str):
    # Tokens are url-safe base64; anything else cannot name a stored file.
    if not token or not all(c.isalnum() or c in "-_" for c in token):
        raise HTTPException(status_code=404, detail="Not found")
    episode = queries.get_episode_by_transcript_token(request.app.state.db, token)
    if episode is None:
        raise HTTPException(status_code=404, detail="Not found")
    path = Path(request.app.state.settings.data_dir) / "transcripts" / f"{token}.json"
    try:
        segments = json.loads(path.read_text())
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="Not found") from None
    return episode, transcripts.correct_names(
        segments, episode.title, episode.description
    )


@router.get("/transcripts/{token}.txt")
async def transcript_txt(token: str, request: Request):
    episode, segments = _load(request, token)
    return PlainTextResponse(
        transcripts.render_txt(episode.title, segments), headers=_NOINDEX
    )


@router.get("/transcripts/{token}.vtt")
async def transcript_vtt(token: str, request: Request):
    _, segments = _load(request, token)
    return PlainTextResponse(
        transcripts.render_vtt(segments), media_type="text/vtt", headers=_NOINDEX
    )


@router.get("/transcripts/{token}")
async def transcript_page(token: str, request: Request):
    episode, segments = _load(request, token)
    return HTMLResponse(
        transcripts.render_html(episode.title, segments), headers=_NOINDEX
    )
