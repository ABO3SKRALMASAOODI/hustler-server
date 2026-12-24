"""One caption style a film, in reading order, readable on the picture behind it (17 Dec 2026 rating, films 13, 14).

Film 13 stacked a page's words out of reading order ("the five / So", "is super / That", "then / And") and set its
payoff line over the speaker's brows while "we're" stayed on the seat; near-black captions ran on dark grey. Film 14
switched caption ink between white, cyan and black and changed caption height from page to page.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import wf1_film as film  # noqa: E402

F = film.F
VOICE = {"cap": dict(font="InterDisplay-Bold.ttf", px=58, track=0)}


def _build(say, seconds_a_word=0.32, **kw):
    tokens = say.split()
    words = dict(duration=len(tokens) * seconds_a_word + 1, words=[
        dict(w=w, start=i * seconds_a_word, end=i * seconds_a_word + seconds_a_word * 0.9, seg=0) for i, w in enumerate(tokens)])
    clock = F.Clock(words, {"segments": [{"say": say}]})
    plan = F.Plan(dict(VOICE), {})
    F.caption_build(plan, clock, "cap", .65, **kw)
    return plan, [i for i in plan.items if i["k"] == "word"]


def test_a_page_too_wide_for_the_seat_is_split_at_the_films_size_never_shrunk():
    say = ("then sex and erotic conversations and devotion and religion as a content category that gets "
           "maximum views on every platform in india")
    plan, caps = _build(say, phrase_ends=[len(say.split()) - 1])
    sizes = {float(plan.voices[c["v"]]["px"]) for c in caps}
    assert sizes == {58.0}
    assert " ".join(c["t"] for c in caps).split() == say.split()


def test_every_word_of_a_page_carries_its_page_so_the_layout_seats_it_as_one_line():
    say = "So the five categories that work, one is horror."
    _, caps = _build(say)
    assert all(isinstance(c.get("page"), int) for c in caps)
    by_page = {}
    for c in caps:
        by_page.setdefault(c["page"], []).append(c["t"])
    assert " ".join(" ".join(v) for _, v in sorted(by_page.items())).split() == say.split()


def test_a_caption_on_a_bright_picture_keeps_its_ink_and_stands_on_a_dark_plate():
    voices = dict(VOICE)
    items = [dict(id="c1", k="word", f=[0, 60], t="That gets a maximum views.", v="cap", x=.2, y=.79, ink="#FFFFFF",
                  role="cap", chunk="caption-p3"),
             dict(id="d1", k="word", f=[0, 60], t="VIEWS", v="cap", x=.4, y=.5, ink="#FFFFFF", role="big")]
    out = film.ink_by_ground(items, voices, [(20, 40)])
    caps = [i for i in out if i["role"] == "cap"]
    assert {i["ink"] for i in caps} == {"#FFFFFF"} and {i["v"] for i in caps} == {"cap"}
    assert [i.get("backplate") for i in caps] == [None, film.DARK_INK, None]
    assert {i["chunk"] for i in caps} == {"caption-p3"}
    # a display word still turns dark on the bright picture
    assert any(i["role"] == "big" and i["ink"] == "#0B0A09" for i in out)


def test_the_podcast_film_sets_no_caption_page_in_the_accent():
    src = open(os.path.join(os.path.dirname(__file__), "wf1_film.py")).read()
    assert "accent_ink=pal[\"accent\"]" not in src and "accent_ink=None" in src


def test_a_type_cards_lines_are_one_text_group_so_they_stay_in_reading_order():
    """19 Dec, Raj 09 remake: a payoff card read "I CAN JUST / EVERYBODY", then the caption, then "OUTWORK": its lines
    were separate layout items and one was seated apart."""
    src = open(os.path.join(os.path.dirname(__file__), "wf1_film.py")).read()
    block = src[src.index("hold_cards = []"):src.index("hold_cards.append(")]
    assert 'text_group=f"hold-card-{a}"' in block


def test_a_type_card_keeps_clear_of_every_word_device_over_its_frames():
    """19 Dec, Raj 13 remake: a hold card "DO ANY OF THAT" sat on a Director word device's "ANY OF THAT"."""
    src = open(os.path.join(os.path.dirname(__file__), "wf1_film.py")).read()
    block = src[src.index("hold_cards = []"):src.index("hold_cards.append(")]
    assert "for q in devices" in block and "palette_menu.REPLACES" in block
