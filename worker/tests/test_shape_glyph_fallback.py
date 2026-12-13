"""p6768 (#2981): an Arabic word card drew missing-glyph boxes for a separator the Arabic face lacks.
The shaper now draws each such letter from a fallback face, in place, and never a .notdef box."""
import os

import pytest

hb = pytest.importorskip("uharfbuzz")

from score import compiler, shape  # noqa: E402


def _arabic_face():
    for name in ("NotoSansArabic-Bold.ttf", "NotoSansArabic-Regular.ttf", "NotoNaskhArabic-Bold.ttf"):
        if compiler.font_path(name):
            return name
    pytest.skip("no Arabic face on this host (set VALMERA_SCRIPT_FONTS)")


def test_separator_missing_from_arabic_face_comes_from_a_fallback_face():
    name = _arabic_face()
    face = shape.Face.get(name)
    if face.font.get_nominal_glyph(ord("•")):
        pytest.skip("this Arabic face holds the bullet itself")
    text = "جورجيت • شيفون • قطن"
    glyphs, adv = face.shape(text)
    assert all(gid != 0 for _, gid, _, _ in glyphs), "a .notdef box would be drawn"
    others = [f for f, _, _, _ in glyphs if f is not face]
    assert len(others) == 2, "both separators are drawn from a fallback face"
    xs = [x for _, _, x, _ in glyphs]
    assert xs == sorted(xs) and adv > 0
    lines, w = face.outline(text, 116)
    assert len(lines) and w > 0
    plain, _ = face.outline("جورجيت  شيفون  قطن", 116)
    assert len(lines) > len(plain)


def test_a_letter_no_face_holds_takes_no_box():
    name = _arabic_face()
    face = shape.Face.get(name)
    glyphs, _ = face.shape("قطن \U000E0001 قطن")
    assert all(gid != 0 for _, gid, _, _ in glyphs)
