"""Flaws in the delivered Marketing batch of 17-18 Dec 2026, fixed at their source in the compositor.

3. Film 04: the two-line title "I DON'T HAVE / THE SOLUTION" at the top (add_text "top", y 0.16) ran up into the burned
   brand mark: the graphics layer never knew the mark's box.
4. Film 02: a typed prompt and the captions could share a region, and "LEVEL PROGRAMMING" read into the code of a
   full-frame assembler listing: the caption's plate was dark on average, so its contrast measure passed it.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import captions as caplib  # noqa: E402
import graphics  # noqa: E402
import keepout  # noqa: E402
import renderer  # noqa: E402

W, H = 1080, 1920


def _title(y=0.16, start=9.18, end=10.6, text="I DON'T HAVE THE SOLUTION"):
    return {"id": "tx1", "text": text, "start": start, "end": end, "template": "title", "x": None, "y": y,
            "entrance": "none", "exit": "none", "size_scale": 1.6}


def _events(texts, keep_out=None):
    return graphics._stack_concurrent(texts, 30.0, (W, H), keep_out=keep_out)


def test_a_top_title_is_placed_clear_of_the_brand_mark():
    mark = renderer._gfx_keep_out(None, W, H, True, None)
    assert mark and mark[0]["kind"] == "mark"
    z = keepout.watermark_zone(W, H)
    before = _events([_title()])[0]
    assert before["top"] < z[3] * H and before["right"] > z[0] * W         # film 04: the title met the mark's box
    after = _events([_title()], mark)[0]
    assert after["top"] >= z[3] * H                                         # now clear of it, below it
    assert after["bottom"] - after["top"] == before["bottom"] - before["top"]   # the same title, never shrunk


def test_a_paid_render_without_the_mark_keeps_the_title_where_it_was():
    assert renderer._gfx_keep_out(None, W, H, False, None) is None
    assert _events([_title()])[0]["top"] == _events([_title()], None)[0]["top"]


def _captions(tmp_path):
    style = {"font_size": 64, "color": "#FFFFFF", "position": "bottom"}
    events = [{"start": 25.0, "end": 26.5, "text": "natural language as"}, {"start": 26.5, "end": 28.0, "text": "so I"}]
    path = str(tmp_path / "captions.ass")
    caplib.write_ass(events, path, style, (W, H))
    return path


def test_a_typed_overlay_never_shares_a_region_with_a_caption(tmp_path):
    path = _captions(tmp_path)
    regions = caplib.caption_regions(path, (W, H))
    assert len(regions) == 2
    cap = regions[0]["box"]
    # the typed prompt laid where the caption is, over its seconds
    typed = dict(_title(y=((cap[1] + cap[3]) / 2) / H, start=25.2, end=28.0, text="> BUILD ME A SIMPLE APP"), size_scale=0.8)
    before = _events([typed])[0]
    assert graphics._hits(before, regions[0])
    after = _events([typed], renderer._gfx_keep_out(path, W, H, False))[0]
    assert not any(graphics._hits(after, r) for r in regions)


def test_a_caption_over_a_busy_picture_gets_its_scrim_even_on_a_dark_plate(tmp_path):
    path = _captions(tmp_path)
    cols, rows = 18, 32
    dark = [40.0] * (cols * rows)

    class Probe:                                   # a dark terminal full of code: dark on average, busy in every cell
        last_details = None

        def __call__(self, times):
            self.last_details = [[60] * (cols * rows) for _ in times]
            return [dark for _ in times]
    firmed = caplib.firm_contrast(path, Probe(), (W, H), cols)
    assert len(firmed) == 2 and all(f["ratio"] <= caplib.CAPTION_BUSY_RATIO for f in firmed)

    class Calm(Probe):
        def __call__(self, times):
            self.last_details = [[4] * (cols * rows) for _ in times]
            return [dark for _ in times]
    assert caplib.firm_contrast(_captions(tmp_path), Calm(), (W, H), cols) == []


def test_the_scrim_wins_over_a_typed_titles_own_glow():
    text = r"{\an5\pos(540,700)\3c&H00FF00&\bord6\blur8}> BUILD ME"
    out = caplib.with_scrim(text, r"{\3c&H000000&\3a&H60&\bord12\blur10}")
    block = out[:out.index("}")]
    assert block.rindex(r"\3c&H000000&") > block.index(r"\3c&H00FF00&")     # the later tag in the block wins
    assert out.endswith("> BUILD ME")
