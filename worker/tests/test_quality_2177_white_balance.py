"""#2177 (p6576, "remove the yellow tint"): 114 calls of guessed colour chains,
because nothing measured the cast; set_grade_window refused temperature < -1
four times; add_custom_filter refused colorbalance ys/ym twice."""
import shutil

import numpy as np
import pytest

import agent_tools
import lutlib
from tools_ext import finish_tools as ft
from tests.test_w1e_tools import Ctx, uploads  # noqa: F401 - fixture

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


def _scene(seed=3):
    rng = np.random.default_rng(seed)
    img = np.zeros((90, 160, 3), float)
    img[:, :60] = (128, 128, 128)            # a grey wall
    img[:, 60:110] = (200, 150, 120)         # skin-ish
    img[:, 110:] = (40, 90, 170)             # a blue shirt
    img += rng.normal(0, 4, img.shape)
    return np.clip(img, 0, 255)


def _cast(img, gains=(1.12, 1.02, 0.72)):
    lin = lutlib.srgb_to_linear(img / 255.0) * np.array(gains)
    return np.clip(lutlib.linear_to_srgb(np.clip(lin, 0, 1)) * 255, 0, 255)


def test_the_measured_balance_removes_a_yellow_cast():
    clean, warm = _scene(), _cast(_scene())
    ca0, cb0, _ = ft.neutral_cast(clean)
    ca, cb, lin = ft.neutral_cast(warm)
    assert cb > cb0 + 8                       # yellow measured
    lut, gains = ft.balance_lut(lin)
    assert gains[2] > 1.1 and gains[0] < 1.0
    fixed = lutlib.apply(lut, warm / 255.0) * 255.0
    ca2, cb2, _ = ft.neutral_cast(fixed)
    assert abs(cb2) < 2.0 and abs(ca2) < 2.0
    # the blue shirt stays blue: a white balance, not a desaturation
    shirt = lutlib.rgb_to_lab(fixed[:, 120:].reshape(-1, 3) / 255.0)
    assert shirt[:, 2].mean() < -20


def test_neutralize_cast_writes_one_balance_per_shot_inserts_included(
        tmp_path, uploads, monkeypatch):   # noqa: F811
    import schemas
    edl = schemas.default_edl(30.0)
    edl["keep"] = [[0.0, 10.0], [12.0, 30.0]]
    edl["inserts"] = [{"id": "in1", "asset_key": "media/7/a.png",
                       "kind": "image", "at_output_s": 10.0, "duration_s": 3.0}]
    edl = schemas.validate_edl(edl, 30.0).model_dump()
    ctx = Ctx(tmp_path, edl=edl)
    warm, cool = _cast(_scene()), _cast(_scene(), (0.85, 1.0, 1.25))

    def frames(c, e, times):
        return [cool if 10.0 <= t < 13.0 else warm for t in times]
    monkeypatch.setattr(ft, "_frames", frames)
    out = ft.match_grade(ctx, to="neutral")
    assert out.startswith("EDL"), out
    items = [i for i in ctx.writes[-1][0]["fx"] if str(i.get("id")).startswith("gwn")]
    spans = sorted((i["start"], i["end"]) for i in items)
    assert (10.0, 13.0) in spans and len(spans) == 3
    assert "b*" in out and "->" in out
    # a second call replaces, never stacks
    ft.neutralize_cast(ctx)
    again = [i for i in ctx.writes[-1][0]["fx"] if str(i.get("id")).startswith("gwn")]
    assert len(again) == 3


def test_grade_values_past_their_range_are_clamped_and_reported(tmp_path, uploads):  # noqa: F811
    ctx = Ctx(tmp_path)
    out = ft.set_grade_window(ctx, start=0, end=5, temperature=-4,
                              split_tone={"shadows": [0, 0.2, 0.6],
                                          "highlights": "ffcc88"})
    assert out.startswith("EDL"), out
    assert "temperature -4 -> -1" in out
    gw = ctx.writes[-1][0]["fx"][-1]
    assert gw["temperature"] == -1.0
    assert gw["split_tone"]["shadows"].startswith("#")
    assert gw["split_tone"]["highlights"] == "#ffcc88"


@needs_ffmpeg
def test_colorbalance_yellow_is_repaired_to_minus_blue():
    chain, notes = agent_tools._repair_chain_options(
        "colorbalance=ys=0.2:ym=-0.3:rm=0.1,eq=contrast=1.1:bogus=3")
    assert chain == "colorbalance=bs=-0.2:bm=0.3:rm=0.1,eq=contrast=1.1"
    assert any("ys=0.2 -> bs=-0.2" in n for n in notes)
    assert any("bogus" in n for n in notes)
    same, none = agent_tools._repair_chain_options("hue=s=0,eq=gamma=1.1")
    assert same == "hue=s=0,eq=gamma=1.1" and not none


def test_a_split_tone_given_as_hue_and_strength_becomes_that_colour(tmp_path, uploads):  # noqa: F811
    """p6562 / p6576 passed {'hue': 30, 'strength': 0.4}: refused as invalid."""
    ctx = Ctx(tmp_path)
    out = ft.set_grade_window(ctx, start=0, end=5, split_tone={
        "shadows": {"hue": 210, "amount": 0.4}, "highlights": {"hue": 30, "strength": 0.4}})
    assert out.startswith("EDL"), out
    st = ctx.writes[-1][0]["fx"][-1]["split_tone"]
    assert st["shadows"] == "#99ccff" and st["highlights"] == "#ffcc99"
