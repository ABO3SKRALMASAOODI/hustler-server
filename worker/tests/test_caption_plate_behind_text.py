"""A caption's plate and shadow sit BEHIND its glyphs (owner, 9 Nov 2026).

Project 5574, render v35 (preview job 137750): set_caption_style gave the
manual captions preset "clean", anchor_y 0.84, a 35% black plate and a thin
shadow. The plate was centred on the preset's anchor (0.80) while the text
sat on the style's own 0.84, so a dark band floated above "dan polanya
sama". The geometry tests fail on the old captions.py; the raster sweep
draws every preset, language, wrap and size through libass and measures the
pixels with caption_qc (the same check the render runs).

    cd worker && PYTHONPATH=.. python -m pytest tests/test_caption_plate_behind_text.py -q
"""
import re
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import caption_qc  # noqa: E402
import captions  # noqa: E402
from timeline import Timeline  # noqa: E402

# The stored style of project 5574 v35 (one of its 32 manual items).
STYLE_5574 = {
    "font": "Montserrat", "size": "m", "color": "#FFFFFF", "preset": "clean",
    "shadow": 1.0, "anchor_y": 0.84, "position": "bottom",
    "animation": "fade", "uppercase": False, "size_scale": 0.733,
    "motion_look": "clean", "single_line": True, "outline_width": 0.0,
    "background_color": "#000000", "background_opacity": 0.35}

_POS = re.compile(r"\\pos\((-?\d+),(-?\d+)\)")
_NUM = re.compile(r"-?\d+")


def _items(text, style, t0=1.0, t1=2.5):
    return [{"start": t0, "end": t1, "text": text, "style": style}]


def _manual_events(text, style, play_res):
    tl = Timeline([[0.0, 30.0]], [], None)
    return captions.events_from_items(_items(text, style), tl,
                                      play_res=play_res)


def _panel_and_text(events):
    panel = next(e for e in events if r"\p1" in e["text"])
    text = next(e for e in events if r"\p1" not in e["text"])
    ys = [int(v) for v in _NUM.findall(panel["text"].split("}", 1)[1])][1::2]
    return (min(ys), max(ys)), int(_POS.search(text["text"]).group(2))


@pytest.mark.parametrize("play_res", [(576, 1024), (1080, 1920)])
def test_5574_plate_is_centred_on_the_caption_text(play_res):
    (y0, y1), text_y = _panel_and_text(
        _manual_events("dan polanya sama", STYLE_5574, play_res))
    # Old code: plate rows 788-851 around a text centre at 860 (576x1024).
    assert abs((y0 + y1) / 2 - text_y) <= 2, (y0, y1, text_y)
    assert y0 < text_y < y1


@pytest.mark.parametrize("anchor_y", [0.12, 0.5, 0.84, 0.95])
@pytest.mark.parametrize("position", ["top", "middle", "bottom"])
def test_every_anchor_puts_the_plate_on_the_text(anchor_y, position):
    style = dict(STYLE_5574, anchor_y=anchor_y, position=position)
    (y0, y1), text_y = _panel_and_text(
        _manual_events("dan polanya sama", style, (1080, 1920)))
    assert abs((y0 + y1) / 2 - text_y) <= 2, (y0, y1, text_y)


def test_transcript_captions_plate_follows_the_style_anchor():
    words = [{"w": w, "t0": i * 0.35, "t1": i * 0.35 + 0.3}
             for i, w in enumerate("dan polanya sama".split())]
    style = dict(STYLE_5574, single_line=None)
    events = captions.events_premium(words, style, play_res=(1080, 1920),
                                     design_version=2)
    panel = next(e for e in events if r"\p1" in e["text"])
    ys = [int(v) for v in _NUM.findall(panel["text"].split("}", 1)[1])][1::2]
    texts = [int(m.group(2)) for e in events if r"\p1" not in e["text"]
             for m in [_POS.search(e["text"])] if m]
    assert texts and min(ys) < min(texts) and max(texts) < max(ys)
    assert abs((min(ys) + max(ys)) / 2 - sum(texts) / len(texts)) < 0.03 * 1920


# ── Raster sweep: libass pixels measured by caption_qc ─────────────────────

FFMPEG = shutil.which("ffmpeg")
LANGS = {
    "id": "dan polanya sama",
    "id-long": "orang sering mikir kalau bisnis bekam itu cuma soal teknik "
               "padahal pemasarannya juga penting sekali",
    "en": "THE WHOLE POINT IS CONSISTENCY",
    "ar": "النمط نفسه في كل مرة",
    "ja": "毎回同じパターンです",
    "de": "Größenwahnsinnige Überraschungsmomente",
}
PLATED = [name for name in captions.PRESETS]


def _burn(tmp_path, text, style, play_res):
    tl = Timeline([[0.0, 30.0]], [], None)
    path = tmp_path / "c.ass"
    events = captions.events_from_items(_items(text, style), tl,
                                        play_res=play_res)
    captions.write_ass(events, str(path), style, play_res=play_res)
    return str(path)


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg with libass")
@pytest.mark.parametrize("preset", PLATED)
@pytest.mark.parametrize("lang", sorted(LANGS))
@pytest.mark.parametrize("play_res", [(576, 1024), (1080, 1920)])
def test_raster_plate_and_shadow_sit_behind_the_glyphs(tmp_path, preset,
                                                       lang, play_res):
    style = dict(STYLE_5574, preset=preset, font=None, single_line=None,
                 shadow=1.5)
    if lang in ("ar", "ja"):
        style["uppercase"] = False
    ass = _burn(tmp_path, LANGS[lang], style, play_res)
    defects = caption_qc.check(ass, *play_res, str(tmp_path / "qc"),
                               fontsdir=captions.FONTS_DIR, ffmpeg=FFMPEG,
                               times=[1.2, 1.75, 2.3])
    assert defects == [], defects


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg with libass")
def test_raster_check_catches_the_5574_plate_offset(tmp_path):
    """The check on the shipped 5574 geometry (plate 63 px above the text
    centre at 576x1024): a plate-offset defect at the caption's frame."""
    W, H = 576, 1024
    path = tmp_path / "old.ass"
    path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 576\nPlayResY: 1024\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: VS1,Montserrat,38,&H00FFFFFF,&H00FFFFFF,&H00101010,"
        "&H96000000,0,0,0,0,100,100,0,0,1,0.0,1.4,5,58,58,0,-1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:13.73,0:00:14.86,VS1,,0,0,0,,{\\an7\\pos(0,0)\\p1"
        "\\1c&H000000&\\fad(180,140)\\1a&HA6&\\bord0\\shad0}m 121 788 l 455 "
        "788 l 455 851 l 121 851\n"
        "Dialogue: 5,0:00:13.73,0:00:14.86,VS1,,0,0,0,,{\\an5\\pos(288,860)}"
        "{\\fad(180,140)}dan polanya sama\n", encoding="utf-8")
    defects = caption_qc.check(str(path), W, H, str(tmp_path / "qc"),
                               fontsdir=captions.FONTS_DIR, ffmpeg=FFMPEG)
    kinds = {d["cause_key"] for d in defects}
    assert "tool:captions:plate-offset" in kinds, defects
    d = next(d for d in defects if d["defect"] == "plate-offset")
    assert 13.73 <= d["t"] < 14.86


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg with libass")
def test_raster_check_catches_cut_text_and_overlapping_items(tmp_path):
    W, H = 576, 1024
    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 576\nPlayResY: 1024\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: A,Montserrat,48,&H00FFFFFF,&H00FFFFFF,&H00101010,"
        "&H96000000,0,0,0,0,100,100,0,0,1,0,0,5,10,10,0,-1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n")
    cut = tmp_path / "cut.ass"
    cut.write_text(head + "Dialogue: 0,0:00:01.00,0:00:02.00,A,,0,0,0,,"
                   "{\\an5\\pos(560,500)}cut by the edge\n", encoding="utf-8")
    kinds = {d["defect"] for d in caption_qc.check(
        str(cut), W, H, str(tmp_path / "q1"), fontsdir=captions.FONTS_DIR,
        ffmpeg=FFMPEG)}
    assert "text-cut" in kinds
    both = tmp_path / "both.ass"
    both.write_text(head + "Dialogue: 0,0:00:01.00,0:00:03.00,A,,0,0,0,,"
                    "{\\an5\\pos(288,500)}first item\n"
                    "Dialogue: 0,0:00:01.50,0:00:02.50,A,,0,0,0,,"
                    "{\\an5\\pos(290,505)}second item\n", encoding="utf-8")
    kinds = {d["defect"] for d in caption_qc.check(
        str(both), W, H, str(tmp_path / "q2"), fontsdir=captions.FONTS_DIR,
        ffmpeg=FFMPEG)}
    assert "type-overlap" in kinds


def _one_line_ass(path, style_tail, text):
    path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 720\nPlayResY: 1280\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: VS4,Inter Display Bold,47,&H00111111,&H00FFFFFF,&H00F2F2F2,"
        f"&H96000000,0,0,0,0,100,100,0,0,1,{style_tail},5,72,72,0,-1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n"
        f"Dialogue: 5,0:00:02.57,0:00:03.67,VS4,,0,0,0,,{text}\n",
        encoding="utf-8")
    return str(path)


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg with libass")
@pytest.mark.parametrize("play_res", [(720, 1280), (1080, 1920)])
def test_976_outlined_caption_shadow_is_not_a_defect(tmp_path, play_res):
    """Ticket #976 (projects 5590 / 5591, 9 Nov 2026): dark text with a
    3.9 px light outline and a 1.8 px shadow, drawn correctly, was filed as
    shadow-offset because the outline was counted as shadow."""
    W, H = play_res
    k = W / 720.0
    ass = _one_line_ass(tmp_path / "c.ass", f"{3.9 * k:.1f},{1.8 * k:.1f}",
                        "{\\an5\\pos(%d,%d)}not trust," % (W // 2,
                                                         int(1011 * k)))
    if (W, H) != (720, 1280):
        text = open(ass, encoding="utf-8").read()
        text = text.replace("PlayResX: 720", f"PlayResX: {W}") \
            .replace("PlayResY: 1280", f"PlayResY: {H}") \
            .replace("Bold,47,", f"Bold,{int(47 * k)},")
        open(ass, "w", encoding="utf-8").write(text)
    defects = caption_qc.check(ass, W, H, str(tmp_path / "qc"),
                               fontsdir=captions.FONTS_DIR, ffmpeg=FFMPEG,
                               times=[3.12])
    assert defects == [], defects


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg with libass")
def test_shadow_off_its_glyphs_is_still_caught(tmp_path):
    """A shadow thrown far from its own (outlined) glyphs stays a defect."""
    ass = _one_line_ass(tmp_path / "c.ass", "3.9,1.8",
                        "{\\an5\\pos(360,1011)\\xshad60\\yshad0}not trust,")
    defects = caption_qc.check(ass, 720, 1280, str(tmp_path / "qc"),
                               fontsdir=captions.FONTS_DIR, ffmpeg=FFMPEG,
                               times=[3.12])
    assert "tool:captions:shadow-offset" in {d["cause_key"] for d in defects}


# Project 6651, EDL v14 (ticket #2635, 7 Dec 2026): seven one-word captions
# in Anton xl x2.6 with the zoom_blur entrance on a 480x854 preview. The
# burned picture was fine, but the QC's 1 fps source has a 1/1 time base,
# so setpts stored whole seconds: 0.475 s drew the 0 s entrance frame
# (165% scale), a false text-cut that filed a P0 and sent the agent round
# add_captions four times.
STYLE_6651 = {
    "font": "Anton", "size": "xl", "color": "#FFFFFF", "anchor_y": 0.68,
    "position": "middle", "tracking": 0.02, "animation": "zoom_blur",
    "uppercase": True, "size_scale": 2.6, "motion_look": "stack",
    "highlight_color": "#DC2626"}


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg with libass")
def test_2635_review_times_are_not_floored_to_whole_seconds(tmp_path):
    W, H = 480, 854
    tl = Timeline([[0.0, 30.0]], [], None)
    items = [{"start": 0.0, "end": 0.95, "text": "STREET",
              "style": STYLE_6651},
             {"start": 1.9, "end": 3.2, "text": "HIGHWAY",
              "style": STYLE_6651}]
    events = captions.events_from_items(items, tl, play_res=(W, H))
    path = tmp_path / "c.ass"
    captions.write_ass(events, str(path), STYLE_6651, play_res=(W, H))
    assert caption_qc.check(str(path), W, H, str(tmp_path / "q"),
                            fontsdir=captions.FONTS_DIR, ffmpeg=FFMPEG,
                            duration=3.2) == []
    # A sub-second time draws that instant: 0.1 s into the entrance the
    # word is still scaled up, at 0.5 s it has settled (fewer pixels).
    _, _, evs = caption_qc.parse(str(path))
    g = tmp_path / "g.ass"
    header, styles, _ = caption_qc.parse(str(path))
    caption_qc._write(str(g), header, styles, evs, glyph_only=True)
    frames = caption_qc.render(str(g), W, H, [0.1, 0.5],
                               captions.FONTS_DIR, FFMPEG)
    early, settled = (int(caption_qc.drawn(f).sum()) for f in frames)
    assert early > settled * 1.3, (early, settled)


# Replay of #2635 on main (8 Dec 2026): the same request drew plain
# (no-preset) captions in the default bold face at xl x2.1 with the punch
# entrance. "AND ABOUT" wrapped to two lines, but "ABOUT" alone was ~580 px
# on a 480 px frame: the line budget floors at 8 characters and the plain
# path had no fit, so the frame edge cut the word (a real text-cut).
STYLE_6651_PLAIN = {
    "size": "xl", "color": "#FFFFFF", "shadow": 4.0, "anchor_y": 0.68,
    "animation": "punch", "uppercase": True, "size_scale": 2.1,
    "motion_look": "stack", "single_line": True, "outline_color": "#000000",
    "outline_width": 8.0, "emphasis_scale": 1.5,
    "highlight_color": "#FFD21F"}


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg with libass")
def test_2635_plain_caption_word_wider_than_frame_is_fitted(tmp_path):
    W, H = 480, 854
    tl = Timeline([[0.0, 30.0]], [], None)
    items = [{"start": 0.0, "end": 0.6, "text": "OUT",
              "style": STYLE_6651_PLAIN},
             {"start": 0.6, "end": 1.4, "text": "AND ABOUT",
              "style": STYLE_6651_PLAIN},
             {"start": 1.4, "end": 2.0, "text": "GOOD",
              "style": STYLE_6651_PLAIN}]
    events = captions.events_from_items(items, tl, play_res=(W, H))
    assert r"\fs" in events[1]["text"]          # ABOUT is sized to fit
    assert r"\fs" not in events[0]["text"]      # OUT already fits
    path = tmp_path / "c.ass"
    captions.write_ass(events, str(path), STYLE_6651_PLAIN, play_res=(W, H))
    assert caption_qc.check(str(path), W, H, str(tmp_path / "q"),
                            fontsdir=captions.FONTS_DIR, ffmpeg=FFMPEG,
                            duration=2.0) == []
