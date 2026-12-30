"""p6889 (replay q1226-land-fc2, land build 091f44cb9): the first cut's hook
title was Chinese and drew as nine missing-character boxes (0-1.4 s), the
Director having given the display word Anton. Every drawn text now sets each
run its face lacks in an installed face that holds the whole run, chosen by
measuring the fonts' character maps, and libass is given that font's file.
Measured on the burned pixels: no .notdef box."""
import os
import shutil
import subprocess

import numpy as np
import pytest

import glyph_faces
import graphics

NOTO = "/Users/masaoodi/Documents/Valmera/.valmera/week-1106/gauntlet/settings/box-noto-fonts"
SCRIPT = os.environ.get("VALMERA_SCRIPT_FONTS") or (
    f"{NOTO}/truetype/noto" if os.path.isdir(f"{NOTO}/truetype/noto") else "/usr/share/fonts/truetype/noto")
CJK = os.environ.get("VALMERA_CJK_FONTS") or (
    f"{NOTO}/opentype/noto" if os.path.isdir(f"{NOTO}/opentype/noto") else "/usr/share/fonts/opentype/noto")
pytestmark = pytest.mark.skipif(not (os.path.isdir(SCRIPT) and os.path.isdir(CJK)
                                     and shutil.which("ffmpeg")),
                                reason="needs the box's Noto fonts and ffmpeg")

TITLES = {"zh": "飞机救援与森林灭火", "ar": "إنقاذ الطائرات", "hi": "विमान बचाव अभियान"}


@pytest.fixture(autouse=True)
def _fonts(monkeypatch):
    monkeypatch.setenv("VALMERA_SCRIPT_FONTS", SCRIPT)
    monkeypatch.setenv("VALMERA_CJK_FONTS", CJK)
    glyph_faces._FACES = None
    glyph_faces._OWN.clear()
    yield
    glyph_faces._FACES = None
    glyph_faces._OWN.clear()


def _missing(text, ass_text):
    """Characters of text that the face each run is set in does not hold."""
    out, fam, i = [], None, 0
    own = glyph_faces.own_face("Anton")
    cur = own
    while i < len(ass_text):
        c = ass_text[i]
        if c == "{":
            j = ass_text.index("}", i)
            for part in ass_text[i + 1:j].split("\\")[1:]:
                if part.startswith("fn"):
                    cur = glyph_faces.own_face(part[2:])
            i = j + 1
            continue
        if not c.isspace() and ord(c) not in cur["cmap"]:
            out.append(c)
        i += 1
    return out


@pytest.mark.parametrize("lang", sorted(TITLES))
def test_each_script_is_set_in_a_face_that_holds_it(lang):
    text = TITLES[lang]
    assert glyph_faces.own_face("Anton") is not None
    assert _missing(text, text)                       # Anton lacks them (the bug)
    got, used = glyph_faces.cover_ass(text, "Anton")
    assert _missing(text, got) == [], got
    assert used and all(os.path.exists(p) for p in used)
    # the run is set whole in one face (one \\fn switch for the run)
    assert got.count("{\\fn") == 2, got


def test_latin_in_its_own_face_is_left_alone():
    assert glyph_faces.cover_ass("THE HOOK", "Anton") == ("THE HOOK", [])


def _burn(tmp, lang, text):
    edl = {"keep": [[0.0, 2.0]], "texts": [{
        "id": "tx.hook.big.0", "text": text, "start": 0.0, "end": 2.0, "x": 0.5, "y": 0.4,
        "font": "Anton", "font_size": 0.09, "color": "#FFFFFF"}]}
    ass = graphics.build_gfx_ass(edl, 2.0, str(tmp / f"{lang}.ass"), play_res=(540, 960))
    assert ass, "no graphics file"
    fd = glyph_faces.fonts_dir_for(graphics.FONTS_DIR, ass)
    out = str(tmp / f"{lang}.png")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=black:s=540x960:d=2", "-vf",
                    f"subtitles=filename='{ass}':fontsdir='{fd}',select=gte(t\\,1)", "-frames:v", "1",
                    out],
                   check=True)
    return out, fd


def _boxes(png):
    """.notdef boxes as libass draws them: a closed rectangular outline (four
    corners, filling its bounding box) with holes inside (an empty frame, or
    Anton's crossed frame)."""
    import cv2
    im = cv2.imread(png, cv2.IMREAD_GRAYSCALE)
    _t, bw = cv2.threshold(im, 128, 255, cv2.THRESH_BINARY)
    cnts, hier = cv2.findContours(bw, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    n = 0
    for i, c in enumerate(cnts):
        if hier[0][i][3] >= 0 or hier[0][i][2] < 0:      # outer contours with holes
            continue
        x, y, w, h = cv2.boundingRect(c)
        if w < 10 or h < 14 or not (0.3 < w / float(h) < 1.2):
            continue
        poly = cv2.approxPolyDP(c, 0.04 * cv2.arcLength(c, True), True)
        if len(poly) == 4 and cv2.contourArea(c) > 0.85 * w * h:
            n += 1
    return n, int((bw > 0).sum())


@pytest.mark.parametrize("lang", sorted(TITLES))
def test_the_burned_title_has_no_missing_glyph_boxes(tmp_path, lang):
    png, fd = _burn(tmp_path, lang, TITLES[lang])
    boxes, ink = _boxes(png)
    assert ink > 800                                  # something was drawn
    assert boxes == 0, (lang, boxes)
    assert fd != graphics.FONTS_DIR                   # libass got the covering font
