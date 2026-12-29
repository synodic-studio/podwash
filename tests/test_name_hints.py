from src.pipeline.name_hints import MAX_HINT_WORDS, name_hints


def test_names_from_title_and_notes():
    hints = name_hints(
        "Weil and the Machine",
        "<p>Ezra Klein talks with Meghan O'Gieblyn about Simone Weil.</p>",
    )
    assert hints == "Weil, Ezra Klein, Meghan O'Gieblyn, Simone Weil"


def test_sentence_openers_and_headings_are_skipped():
    hints = name_hints(
        "Party Psychology (WHY WE CELEBRATE)",
        "Rituals. Campfires are in our DNA, and Dr. Danielle Brick explains why.",
    )
    assert hints == "Party Psychology, Danielle Brick"


def test_runs_stop_at_tags_and_punctuation():
    hints = name_hints(
        "Episode",
        '<a href="https://x.test">Google Scholar</a> Visit Dr. Kelley Gullo-Wight’s site',
    )
    assert hints == "Google Scholar, Kelley Gullo-Wight"


def test_none_without_names():
    assert name_hints("the quiet hour", "a talk about nothing much") is None


def test_hint_budget_is_capped():
    notes = ", ".join(f"Guest{i} Surname{i}" for i in range(100))
    hints = name_hints("x", notes)
    assert len(hints.replace(",", "").split()) <= MAX_HINT_WORDS
