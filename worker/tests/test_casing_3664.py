"""#3664: Turkish titles in capitals lost their dots (BIZIM for BİZİM)."""
import contextvars

import pytest

import captions
import casing
import graphics
import motion_engine
from scene.palette import type as palette_type
from timeline import Timeline
from typeset import voices

TR, EN = {"language": "tr"}, {"language": "en"}


def said(index, fn, *a):
    def run():
        casing.speak(index)
        return fn(*a)
    return contextvars.copy_context().run(run)


@pytest.mark.parametrize("fn", [
    casing.upper,
    lambda t: voices.cased(t, "upper"),
    lambda t: palette_type.cased(t, {"case": "upper"}),
    lambda t: captions._display_word(t, True),
    lambda t: captions._display_word_v2(t, True),
])
def test_capitals_follow_the_film(fn):
    assert said(TR, fn, "bizim ışık") == "BİZİM IŞIK"
    assert said({"language": "tr-TR"}, fn, "kendi") == "KENDİ"
    assert said(EN, fn, "bizim city") == "BIZIM CITY"


def test_small_letters_and_a_film_with_no_language():
    assert said(TR, casing.lower, "BİZİM IŞIK") == "bizim ışık"
    assert said(EN, casing.lower, "CITY") == "city"

    def two_films():
        casing.speak(TR)
        casing.speak({})                    # says nothing: still Turkish
        assert casing.upper("i") == "İ"
        casing.speak({"language": None, "words": []})   # the next film
        return casing.upper("i")
    assert contextvars.copy_context().run(two_films) == "I"


def test_a_drawn_title_and_caption_carry_the_dot(tmp_path):
    words = [dict(w="bizim", t0=0.2, t1=0.6), dict(w="kendi", t0=0.7, t1=1.1)]
    index = {"language": "tr", "video": {"duration": 3}, "words": words,
             "sentences": [dict(t0=0.2, t1=1.1, text="bizim kendi")]}
    edl = {"keep": [[0.0, 3.0]], "captions": {
        "mode": "from_transcript", "style": {"preset": "beast"}}}

    def draw():
        cap = captions.build_ass(edl, index, Timeline(edl["keep"], [], []),
                                 str(tmp_path / "c.ass"))
        gfx = graphics.build_gfx_ass({"texts": [dict(
            id="t", text="bizim kendi", start=0, end=2, template="title",
            uppercase=True)]}, 3.0, str(tmp_path / "g.ass"), (1080, 1920))
        return [open(p, encoding="utf-8").read() for p in (cap, gfx)]
    for ass in contextvars.copy_context().run(draw):
        assert "BİZİM" in ass and "BIZIM" not in ass


def test_a_page_reads_the_language_and_others_are_untouched():
    doc = said(TR, motion_engine.build_document, "<b>x</b>")
    assert "<html lang=tr>" in doc and "toLocaleUpperCase" in doc
    assert "lang=" not in said(EN, motion_engine.build_document, "<b>x</b>")
