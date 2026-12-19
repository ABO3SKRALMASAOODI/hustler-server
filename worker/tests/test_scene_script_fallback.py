"""#1885: a Director film whose words are in Thai, Korean, Tamil, Hindi, Japanese or Arabic with a
Latin mark fell back to the chain ("no font here covers ..."), although the image carries every one of
those scripts (fonts-noto-core, fonts-noto-cjk). Each word must now be drawn whole, in its script's
face, with no note that strict mode refuses."""
import os

import pytest

from scene import compile as C
from scene import type as T
from scene import type_atlas as TA

pytest.importorskip("uharfbuzz")

# The exact words production failed on (events 43636, 45105, 141068, 141141, 142457, 142562, 144272, 4 Dec, 12 Dec).
WORDS = ["ภาพชัด", "หรือ ภาพเบลอ?", "너를", "머리는", "ஏன்", "अगर", "तालीम", "पास जाओ", "蝶と鬼",
         "الكويت · البحرين · الإمارات", "جورجيت ·", "một ngôi nhà nhỏ", "вариант"]


def _have(name):
    try:
        T.find_font(name)
        return True
    except FileNotFoundError:
        return False


needs_scripts = pytest.mark.skipif(
    not all(_have(n) for n in ("NotoSansThai-Bold.ttf", "NotoSansTamil-Bold.ttf", "NotoSansDevanagari-Bold.ttf",
                               "NotoSansCJK-Bold.ttc", "NotoSansArabic-Bold.ttf")),
    reason="fonts-noto-core / fonts-noto-cjk are not installed (the image and CI carry them)")


@pytest.fixture(autouse=True)
def _fresh_chain():
    T._chain = None
    yield
    T._chain = None


@needs_scripts
@pytest.mark.parametrize("text", WORDS)
@pytest.mark.parametrize("font", ["InterDisplay-Bold.ttf", "InstrumentSerif-Italic.ttf"])
def test_every_script_is_drawn_and_strict_accepts_it(text, font):
    notes = []
    o = TA.outline_sprite(text, {"font": font, "px": 58}, 1080, 2, 0, notes.append)
    assert len(o["lines"]) > 0
    face = T.Face.get(font)
    assert not face.missing(text), text
    assert not [g for g in face.shape(text, 100)[0] if g[0] == 0]
    assert not [n for n in notes if any(s in n for s in C.STRICT)], notes


@needs_scripts
def test_a_mark_no_script_face_has_goes_to_the_voice_face_not_a_box():
    face = T.Face.get("InterDisplay-Bold.ttf")
    runs = face.runs("หรือ?")
    assert [os.path.basename(f.path) for f, _ in runs] == ["NotoSansThai-Bold.ttf", "InterDisplay-Bold.ttf"]
    assert "".join(t for _, t in runs) == "หรือ?"


@needs_scripts
def test_right_to_left_runs_keep_reading_order_on_the_page():
    face = T.Face.get("InterDisplay-Bold.ttf")
    glyphs, adv = face.shape("الكويت · البحرين", 100)
    xs = [x for _, x, _ in glyphs]
    assert xs == sorted(xs) and adv > 0
    # the first word read (الكويت) sits at the right end of the line
    first, _ = T.Face.get("NotoSansArabic-Bold.ttf").shape("الكويت", 100)
    assert int(glyphs[-1][0]) == first[-1][0]


def test_a_word_the_face_draws_is_shaped_exactly_as_before():
    face = T.Face.get("InterDisplay-Bold.ttf")
    assert face.shape("Robotę PÓŁTORA", 100, 2.0) == face._shape_one("Robotę PÓŁTORA", 2.0)
    assert all(type(g[0]) is int for g in face.shape("Robotę", 100)[0])
