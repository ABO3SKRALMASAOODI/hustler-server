"""p6771 (#2985): the program opened on the tail of an earlier sentence and the hook read 'CRIMES. FOR ONE THING'."""
from types import SimpleNamespace

import first_cut


def _ctx(text, keep_from):
    words = [{"w": w, "t0": 0.4 * k, "t1": 0.4 * k + 0.3} for k, w in enumerate(text.split())]
    return SimpleNamespace(index={"words": words}, first_cut_q1=True,
                           latest_edl=lambda: {"json": {"keep": [[keep_from, 60.0]]}})


def test_an_opening_that_starts_inside_a_sentence_skips_to_the_next_one():
    # the source sentence "... for these crimes." began before the program's first second
    ctx = _ctx("He was charged for these crimes. The evidence room was never locked that night.", 1.55)
    text, _end = first_cut.spoken_opening(ctx)
    assert "crimes" not in text.lower()
    assert text.lower().replace("*", "").startswith("the evidence room")


def test_an_opening_on_a_sentence_start_keeps_its_first_words():
    ctx = _ctx("Nobody locked the evidence room. Not once.", 0.0)
    text, _end = first_cut.spoken_opening(ctx)
    assert text.lower().replace("*", "").startswith("nobody")


def test_a_fragment_opening_falls_to_the_scouts_written_hook():
    import talk_craft
    got = talk_craft.title_choice(("for one thing", 2.0), False, "THE ROOM NOBODY LOCKED")
    assert got == ("THE ROOM NOBODY LOCKED", 3.0)
