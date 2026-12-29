"""Build Whisper hotwords from an episode's title and show notes.

Show notes spell guests and places correctly where Whisper guesses
("O'Giblin" for O'Gieblyn), so their proper names are offered to the decoder
as hotwords. The list stays short because hotwords share Whisper's prompt
budget with the decoding context.
"""

import html
import re

MAX_HINT_WORDS = 40

# Capitalized words that start sentences or headings rather than name anyone.
_COMMON = {
    "A",
    "An",
    "And",
    "As",
    "At",
    "But",
    "By",
    "For",
    "From",
    "He",
    "Her",
    "His",
    "How",
    "I",
    "If",
    "In",
    "Is",
    "It",
    "Its",
    "Our",
    "She",
    "So",
    "That",
    "The",
    "Their",
    "There",
    "These",
    "They",
    "This",
    "To",
    "We",
    "What",
    "When",
    "Where",
    "Which",
    "Who",
    "Why",
    "With",
    "You",
    "Your",
    "Follow",
    "Visit",
    "More",
    "Other",
    "Also",
    "Plus",
    "Today",
    "Episode",
    "Listen",
    "Subscribe",
    "Support",
    "Sponsors",
    "Transcript",
    "Learn",
}

_TAG = re.compile(r"<[^>]+>")
_URL = re.compile(r"https?://\S+")
# Names never span punctuation, so runs are found within clauses only.
_CLAUSE = re.compile(r"[.,;:!?()\[\]\"“”|/&\n]+|\s[-–—]\s")
# A run of capitalized words, allowing apostrophes and hyphens
# ("Danielle Brick", "Gullo-Wight", "O'Gieblyn", "Simone de Beauvoir").
_NAME_RUN = re.compile(
    r"[A-Z][\w'’\-]*(?: (?:[A-Z][\w'’\-]*|de|van|von|da|la|del)(?![\w'’\-]))*"
)
_POSSESSIVE = re.compile(r"['’]s$")
_TITLES = {"Dr", "Mr", "Mrs", "Ms", "Prof"}


def name_hints(title: str, description: str | None = None) -> str | None:
    """Return a hotwords string of proper names, or None when there are none."""
    text = "\n".join(part for part in (title, description) if part)
    text = _URL.sub(" ", html.unescape(_TAG.sub("\n", text)))
    clauses = _CLAUSE.split(text)

    seen: set[str] = set()
    words: list[str] = []
    phrases: list[str] = []
    matches = (m for clause in clauses for m in _NAME_RUN.finditer(clause))
    for match in matches:
        tokens = [_POSSESSIVE.sub("", t) for t in match.group(0).split()]
        while tokens and (tokens[0] in _COMMON or tokens[0] in _TITLES):
            tokens.pop(0)
        if any(len(t) > 1 and t.isupper() for t in tokens):
            continue  # shouty headings ("WHY WE CELEBRATE"), not names
        # A lone capitalized word usually starts a sentence; keep it only
        # when the show notes repeat it, which names do and openers don't.
        if not tokens or (len(tokens) == 1 and _count(text, tokens[0]) < 2):
            continue
        phrase = " ".join(tokens)
        if phrase.lower() in seen:
            continue
        if len(words) + len(tokens) > MAX_HINT_WORDS:
            break
        seen.add(phrase.lower())
        words.extend(tokens)
        phrases.append(phrase)
    return ", ".join(phrases) or None


def _count(text: str, word: str) -> int:
    return len(re.findall(rf"(?<![\w'’-]){re.escape(word)}(?![\w'’-])", text))
