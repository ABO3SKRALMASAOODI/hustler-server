"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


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
