"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


class _SameCtx(_VolCtx):
    def write_edl(self, edl, desc):
        if edl == self._edl["json"]:
            return "NO CHANGE — the EDL is identical to v1"
        return super().write_edl(edl, desc)


def test_mute_is_silence_and_reports_it():
    # p6407 (#2117): -60 left speech a checker heard; -90 said NO CHANGE.
    ctx = _VolCtx({"keep": [[0.0, 6.31]], "frame": {"ratio": "9:16"}})
    res = agent_tools.set_volume(ctx, 0, 6.31, -120)
    assert "MUTED" in res
    assert ctx.written["volume"][0]["gain_db"] == -60.0
    assert renderer._source_gain_expr(-60.0) == "0"
    assert renderer._source_gain_expr(-12.0) == "-12.0dB"


def test_mute_again_says_already_silent():
    edl = {"keep": [[0.0, 6.31]], "frame": {"ratio": "16:9"},
           "volume": [{"start": 0.0, "end": 6.31, "gain_db": -60.0}]}
    ctx = _SameCtx(edl, width=1920, height=1080)
    res = agent_tools.set_volume(ctx, 0, 6.31, -90)
    assert res.startswith("ALREADY SILENT")


def test_lowercase_title_is_drawn_lowercase_and_reported_as_drawn():
    import graphics
    tpl = graphics.TEMPLATES["title"]
    assert tpl["uppercase"] is True
    assert graphics.drawn_text({"text": "just a little vibe"}, tpl) \
        == "just a little vibe"
    assert graphics.drawn_text({"text": "Open the Website"}, tpl) \
        == "OPEN THE WEBSITE"
    assert graphics.drawn_text({"text": "keep me", "uppercase": True}, tpl) \
        == "KEEP ME"
    assert graphics.drawn_text({"text": "Keep Me", "uppercase": False}, tpl) \
        == "Keep Me"


def test_step_card_with_eyebrow_fits_instead_of_refusing():
    # p6460 (#2156): four calls, each refused "too dense (eyebrow line)".
    import editorial_graphics as eg
    res = eg.compose(id="step1", kind="chapter", text="Open the MMM website",
                     eyebrow="STEP 1", start=2.0, end=6.0,
                     box=[0.06, 0.78, 0.5, 0.92], treatment="panel",
                     palette="ink", motion="settle", W=1920, H=1080,
                     fit="auto")
    sizes = {r["id"].split("__")[1]: r["font_size"] for r in res["texts"]}
    assert min(sizes.values()) >= eg.MIN_CARD_FONT
    x0, y0, x1, y1 = res["fit"]["box"]
    assert y1 - y0 > 0.14 and 0.03 <= y0 and y1 <= 0.97
    assert any("card enlarged" in n for n in res["fit"]["notes"])


def test_motion_template_near_name_and_text_fields_are_carried():
    # p6460 (#2159): 'chapter' refused, then chapter_title {text, eyebrow}
    # refused "needs 'title'".
    import motion_templates as mt
    assert mt.resolve("chapter") == (
        "chapter_title", "template 'chapter' resolved to 'chapter_title'")
    assert mt.resolve("chapter_title") == ("chapter_title", None)
    params, notes = mt.adapt_params(
        "chapter_title", {"text": "Open the website", "eyebrow": "STEP 01"})
    clean = mt.check_params("chapter_title", params)
    assert clean["title"] == "Open the website"
    assert clean["label"] == "STEP 01"
    assert notes == ["text → title", "eyebrow → label"]
    # A caller who used the template's own fields is untouched.
    same, none = mt.adapt_params("chapter_title", {"title": "Go"})
    assert same == {"title": "Go"} and none == []
