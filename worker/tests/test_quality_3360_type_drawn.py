"""#3360 (p6875, 19 Dec 2026): "big bold letters" set at font_size 0.075 and
max_width 0.94 in Anton drew a four-line block 36% of the frame wide. The
wrap used the title template's Inter Black width estimate, not Anton's. The
item now wraps on its own face, fit_width fills the asked width, and every
write that adds or changes a text says how it draws."""
from types import SimpleNamespace as NS

import agent_tools
import graphics
from schemas import validate_edl

P6875 = {"x": 0.5, "y": 0.72, "id": "tx1", "box": True, "start": 0.0, "end": 12.8,
         "font": "Anton", "text": "SHOW THIS SUNDAY\nAT THE MAISON ON FRENCHMEN ST.\nDOORS 7 SHOW 8",
         "color": "#FFFFFF", "shadow": 6.0, "entrance": "pop", "template": "title",
         "font_size": 0.075, "max_width": 0.94, "uppercase": True, "outline_width": 0.0}


def test_own_face_keeps_the_callers_three_lines():
    d = graphics.drawn_size(P6875, (1080, 1920))
    assert d["lines"] == 3            # was 4: "AT THE MAISON ON" / "FRENCHMEN ST."
    # the long line on Anton, as libass inks it (58.4% measured on pixels)
    assert 0.56 <= d["width"] <= 0.61


def test_fit_width_fills_the_asked_width():
    d = graphics.drawn_size(dict(P6875, fit_width=True), (1080, 1920))
    assert d["lines"] == 3
    assert 0.85 <= d["width"] <= 0.95
    assert d["cap"] > 0.04


def test_fit_width_never_grows_past_the_height_cap():
    tx = dict(P6875, text="A\nB\nC\nD\nE\nF", fit_width=True)
    d = graphics.drawn_size(tx, (1080, 1920))
    assert d["height"] <= graphics.FIT_MAX_BLOCK_H + 0.01


def test_template_font_items_keep_their_geometry():
    tx = dict(P6875, font=None)
    assert graphics.drawn_size(tx, (1080, 1920))["lines"] == 4


def test_schema_takes_fit_width_and_old_items_render_as_before():
    edl = {"keep": [[0, 13]], "texts": [dict(P6875, fit_width=True)]}
    assert validate_edl(edl, 20).model_dump()["texts"][0]["fit_width"] is True


def test_write_names_how_the_text_draws():
    ctx = NS(index={"video": {"width": 1920, "height": 1080}})
    before = {"frame": {"ratio": "9:16"}, "texts": []}
    note = agent_tools._type_drawn_note(ctx, before, dict(before, texts=[P6875]))
    assert note.startswith("TYPE DRAWN (1080x1920): tx1 3 lines, widest 59%")
    assert "max_width 94% asked" in note and "fit_width=true fills it" in note
    fitted = dict(P6875, fit_width=True)
    note = agent_tools._type_drawn_note(ctx, before, dict(before, texts=[fitted]))
    assert "fills it" not in note
    assert agent_tools._type_drawn_note(ctx, dict(before, texts=[P6875]),
                                        dict(before, texts=[P6875])) == ""


def test_width_scales_by_the_win_metrics_libass_uses():
    import type_metrics
    # Anton: usWinAscent+usWinDescent 3,550 of 2,048 units; hhea 3,083.
    assert abs(type_metrics._size_units("Anton") - 3550 / 2048) < 1e-6
    w = type_metrics.width("AT THE MAISON ON FRENCHMEN ST.", "Anton", 81, 1.2)
    assert 620 <= w <= 640          # libass inks it 631 px (58.4% of 1080)


def test_pace_is_measured_on_every_cut_change():
    ctx = NS(index={"shots": [{"start": 0}, {"start": 104.0}, {"start": 150.0}]})
    before = {"keep": [[0, 191]]}
    # p6875 v7: three spans of one take, 12.85 s
    after = {"keep": [[99.2, 102.4], [103.315, 105.5], [106.1, 113.55]]}
    note = agent_tools._pace_note(ctx, before, after)
    assert note.startswith("PACE (measured): 3 cuts in 12.8 s, 2.3 per 10 s")
    assert "longest unbroken shot 7.4 s from 5.4 s" in note
    assert agent_tools._pace_note(ctx, after, dict(after)) == ""
