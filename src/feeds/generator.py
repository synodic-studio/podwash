"""Generate output RSS XML for proxy feeds."""

from datetime import datetime, timezone
from xml.sax.saxutils import escape

from src.database.models import Episode, EpisodeStatus, Feed

# Status prefixes for episode titles
_STATUS_PREFIX = {
    EpisodeStatus.NEW: "\u25cb",  # ○ tap to request ad-free version
    EpisodeStatus.PENDING: "\u25d0",  # ◐ queued for worker
    EpisodeStatus.DOWNLOADING: "\u25d0",  # ◐
    EpisodeStatus.TRANSCRIBING: "\u25d0",  # ◐
    EpisodeStatus.CLASSIFYING: "\u25d0",  # ◐
    EpisodeStatus.EDITING: "\u25d0",  # ◐
    EpisodeStatus.FAILED: "\u2718",  # ✘
}


def generate_feed_xml(
    feed: Feed,
    episodes: list[Episode],
    base_url: str,
) -> str:
    """
    Generate RSS 2.0 XML for a proxy feed.

    All episodes point to our proxy audio URL. The audio endpoint handles:
    - Completed: serves processed (ad-free) audio
    - In progress: serves a short notification clip
    - Pending: serves a short notification clip and triggers processing

    Title prefixes indicate status:
    - | = ad-free audio is ready
    - ○ = not yet processed (tap to trigger)
    - ◐ = currently processing
    - ✘ = failed (tap to retry)

    Auto-processed episodes stay hidden until they finish, so in practice
    the only prefix ever seen on one is `|`.
    """
    feed_url = f"{base_url}/feeds/{feed.slug}.xml"
    display_name = f"\U0001fae7 {feed.name}"  # 🫧 bubbles prefix

    xml_parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:podcast="https://podcastindex.org/namespace/1.0">',
        "  <channel>",
        f"    <title>{escape(display_name)}</title>",
        f"    <description>Ad-free proxy of {escape(feed.name)}</description>",
        f"    <link>{escape(feed_url)}</link>",
        "    <language>en-us</language>",
        f"    <lastBuildDate>{_rfc2822_now()}</lastBuildDate>",
        f'    <atom:link href="{escape(feed_url)}" rel="self" type="application/rss+xml" xmlns:atom="http://www.w3.org/2005/Atom"/>',
    ]

    if feed.image_url:
        img = escape(feed.image_url)
        xml_parts.append(f'    <itunes:image href="{img}"/>')
        xml_parts.append("    <image>")
        xml_parts.append(f"      <url>{img}</url>")
        xml_parts.append(f"      <title>{escape(feed.name)}</title>")
        xml_parts.append(f"      <link>{escape(feed_url)}</link>")
        xml_parts.append("    </image>")

    for episode in episodes:
        if episode.status == EpisodeStatus.COMPLETED and episode.clean_token:
            audio_url = f"{base_url}/audio/clean/{episode.clean_token}.mp3"
        else:
            audio_url = f"{base_url}/audio/{feed.id}/{episode.id}.mp3"
        # Publish under the GUID minted at the last completion, falling back
        # to the source GUID for an episode that has never been processed.
        # A podcast app keys played/archived state off the GUID, so a fresh
        # one is what lifts a finished episode back out of the archive. It
        # changes only on completion, never on expiry, so an episode whose
        # audio aged out stays put instead of re-announcing itself.
        feed_guid = episode.publication_guid or episode.guid
        pub_date = _format_pub_date(episode.pub_date)
        transcript_url = (
            f"{base_url}/transcripts/{episode.transcript_token}"
            if episode.transcript_token
            else None
        )
        desc = escape(
            _with_transcript_link(episode.description or episode.title, transcript_url)
        )
        # Completed means the same thing to a listener however the episode got
        # queued, so it gets one marker regardless of how it was requested.
        if episode.status == EpisodeStatus.COMPLETED:
            title = f"|{episode.title}"
        else:
            prefix = _STATUS_PREFIX.get(episode.status, "○")
            title = f"{prefix} {episode.title}"

        xml_parts.append("    <item>")
        xml_parts.append(f"      <title>{escape(title)}</title>")
        xml_parts.append(f"      <description>{desc}</description>")
        xml_parts.append(f"      <pubDate>{pub_date}</pubDate>")
        # Estimate byte length from duration (128kbps MP3 = 16KB/s)
        length = (episode.duration_seconds or 0) * 16000
        xml_parts.append(
            f'      <enclosure url="{escape(audio_url)}" length="{length}" type="audio/mpeg"/>'
        )
        xml_parts.append(f'      <guid isPermaLink="false">{escape(feed_guid)}</guid>')
        if transcript_url:
            xml_parts.append(
                f'      <podcast:transcript url="{escape(transcript_url)}.vtt" type="text/vtt"/>'
            )

        if episode.duration_seconds:
            xml_parts.append(
                f"      <itunes:duration>{_format_duration(episode.duration_seconds)}</itunes:duration>"
            )

        xml_parts.append("    </item>")

    xml_parts.append("  </channel>")
    xml_parts.append("</rss>")

    return "\n".join(xml_parts)


def _with_transcript_link(description: str, url: str | None) -> str:
    """Append a Transcript line as the description's last line.

    Source descriptions are usually HTML, which apps render; plain-text ones
    get a bare URL that apps turn into a link.
    """
    if not url:
        return description
    if "<" in description and ">" in description:
        return f'{description}<p><a href="{url}">Transcript</a></p>'
    return f"{description}\n\nTranscript: {url}"


def _rfc2822_now() -> str:
    """Current time in RFC 2822 format."""
    return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def _format_pub_date(dt: datetime | None) -> str:
    """Format a datetime as RFC 2822, or return current time if None."""
    if dt is None:
        return _rfc2822_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime("%a, %d %b %Y %H:%M:%S %z")


def _format_duration(seconds: int) -> str:
    """Format seconds as HH:MM:SS."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"
