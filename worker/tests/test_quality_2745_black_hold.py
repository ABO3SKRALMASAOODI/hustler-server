"""#2745 regression on quality/tools-1208 (q1208 p6665 req1/req3, exported
pixels): blacks lifted film-wide (darkest tenth 37-48 against 18, the black
ending at Y 38, req1 milky at 53) and a +9..13 luma flash at every angle
dissolve. Black and white now stay where they are in every grade path that
lifted them, and a dissolve is levelled across its own frames."""
import shutil
import subprocess

import numpy as np
import pytest

import angle_level as AL
import gradewin
import lutlib
import renderer
import schemas
from tools_ext import finish_tools as ft
from tests.test_w1e_tools import Ctx, uploads  # noqa: F401 - fixture

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


def _grey(chain, value):
    hexv = f"{value:02x}" * 3
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"color=c=0x{hexv}:s=16x16", "-frames:v", "1", "-vf",
         f"format=yuv444p,{chain},format=rgb24", "-f", "rawvideo", "-"],
        capture_output=True, timeout=30).stdout
    return tuple(out[:3])


def _px(lo, hi, n=4000, seed=0):
    rng = np.random.default_rng(seed)
    v = rng.uniform(lo, hi, n)
    return np.stack([v, v * 0.97, v * 0.94], axis=1)


def test_the_levelling_cube_never_lifts_the_black_floor():
    # the angle has deep blacks; the hero is greyer (its darks sit higher)
    src = _px(2, 200)
    hero = _px(40, 215, seed=1)
    lut = AL.level_lut(src, hero)
    dark = np.array([[0, 0, 0], [6, 6, 6], [10, 10, 10]], float) / 255.0
    after = lutlib.apply(lut, dark) * 255.0
    assert np.all(after <= dark * 255.0 + 3.0), after
    # the body of the tone range still moves toward the hero
    mid = lutlib.apply(lut, np.array([[110, 107, 103]], float) / 255.0)
    assert mid[0, 0] * 255.0 > 115


def test_a_cast_fades_out_at_black_and_white():
    src = _px(2, 250)
    hero = _px(2, 250, seed=2) * np.array([1.0, 0.9, 0.75])
    lut = AL.level_lut(src, hero)
    blk = lutlib.apply(lut, np.zeros((1, 3))) * 255.0
    wht = lutlib.apply(lut, np.ones((1, 3))) * 255.0
    assert blk.max() <= 2.0 and wht.min() >= 250.0, (blk, wht)


@needs_ffmpeg
@pytest.mark.parametrize("gc", [{"exposure": 0.4}, {"shadows": 0.6},
                                {"contrast": 0.85},
                                {"exposure": 0.3, "contrast": 0.92,
                                 "shadows": 0.16}])
def test_custom_grade_keeps_black_black(gc):
    chain = renderer.grade_custom_chain(gc)
    assert "brightness" not in chain
    assert max(_grey(chain, 0)) <= 3, (gc, _grey(chain, 0))


@needs_ffmpeg
def test_exposure_still_brightens_the_picture():
    chain = renderer.grade_custom_chain({"exposure": 0.4})
    assert _grey(chain, 100)[0] > 112


def test_a_flatter_window_keeps_its_ends():
    t = gradewin.y_table(contrast=0.85)
    assert t[16] == 16 and t[235] == 235
    assert t[200] < 200 and t[60] > 60          # still flatter in the body


def test_the_dissolve_span_is_read_off_the_frames():
    a, b = np.array([30, 50, 70, 20, 5, 10.]), np.array([45, 62, 78, 9, 2, 4.])
    times = [k / 25.0 for k in range(50)]
    vecs = []
    for k in range(50):
        m = min(1.0, max(0.0, (k - 15) / 20.0))     # frames 15..35 dissolve
        vecs.append(a * (1 - m) + b * m)
    t0, t1 = AL.transition_span(times, vecs, 25 / 25.0)
    assert 14 / 25.0 <= t0 <= 18 / 25.0 and 32 / 25.0 <= t1 <= 36 / 25.0


@needs_ffmpeg
def test_a_dissolve_is_levelled_across_its_frames(tmp_path, uploads):  # noqa: F811
    src = tmp_path / "dissolve.mp4"
    parts = ["[0:v]trim=0:13,setpts=PTS-STARTPTS[a]",
             "[0:v]trim=13:24,setpts=PTS-STARTPTS,"
             "eq=brightness=0.13:saturation=0.45:contrast=0.8[b]",
             "[a][b]xfade=transition=fade:duration=1:offset=12[v]"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=25:duration=24",
                    "-filter_complex", ";".join(parts), "-map", "[v]",
                    "-c:v", "libx264", "-g", "50", "-pix_fmt", "yuv420p",
                    str(src)], check=True)
    edl = schemas.validate_edl(schemas.default_edl(23.0), 23.0).model_dump()
    ctx = Ctx(tmp_path, edl=edl, proxy=str(src))
    out = ft.match_grade(ctx, hero_t=4.0, to="angles")
    assert out.startswith("EDL"), out
    wins = [w for w in ctx.writes[-1][0]["fx"]
            if str(w.get("id")).startswith("gwa")]
    assert wins, out
    w = min(wins, key=lambda x: x["start"])
    fps = ft._fps(ctx)
    # the levelled angle's window opens where the dissolve starts and its
    # ramp ends where the dissolve ends: no frame of it plays un-levelled
    assert 11.7 <= w["start"] <= 12.3, w
    ramp_end = w["start"] + w["ramp_in_f"] / fps
    assert 12.7 <= ramp_end <= 13.3, (w, fps)


def test_a_manual_lift_on_a_levelled_span_says_so(tmp_path, uploads):  # noqa: F811
    edl = schemas.validate_edl(schemas.default_edl(30.0), 30.0).model_dump()
    edl["fx"] = [{"id": "gwa1", "type": "grade_window", "stage": "world",
                  "start": 12.0, "end": 20.0,
                  "lut": {"asset_key": "generated/7/lut-a.cube",
                          "strength": 1.0, "origin": "match"},
                  "device": "grade_shot_match"}]
    ctx = Ctx(tmp_path, edl=edl)
    out = ft.set_grade_window(ctx, start=14.0, end=18.0, ev=0.5, id="gwb1")
    assert out.startswith("EDL") and "gwa1" in out, out
    assert any(w.get("id") == "gwb1" for w in ctx.writes[-1][0]["fx"])


def test_a_black_floor_shared_by_many_quantiles_stays_black():
    # a fifth of the angle is a black bar; the hero is greyer everywhere
    rng = np.random.default_rng(3)
    bar = np.zeros((1000, 3)) + rng.uniform(0, 1.5, (1000, 1))
    src = np.concatenate([bar, _px(30, 200, n=4000)])
    hero = _px(55, 215, n=5000, seed=4)
    lut = AL.level_lut(src, hero)
    dark = np.array([[0, 0, 0], [1, 1, 1], [2, 2, 2]], float) / 255.0
    after = lutlib.apply(lut, dark) * 255.0
    assert np.all(after <= dark * 255.0 + 3.0), after


def test_ramps_on_a_short_section_fit_inside_it(tmp_path, uploads, monkeypatch):  # noqa: F811
    """p6694 (real recital, 9 Dec): a 1.6 s section between two long
    dissolves got 48 + 48 ramp frames; the schema refused the whole commit
    and no angle was levelled."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg")
    src = tmp_path / "short.mp4"
    lift = "eq=brightness=0.13:saturation=0.45:contrast=0.8"
    parts = ["[0:v]trim=0:13,setpts=PTS-STARTPTS[a]",
             f"[0:v]trim=13:24,setpts=PTS-STARTPTS,{lift}[b]",
             "[0:v]trim=0:12,setpts=PTS-STARTPTS[c]",
             "[a][b]xfade=transition=fade:duration=1:offset=12[ab]",
             "[ab][c]xfade=transition=fade:duration=1:offset=14[v]"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=25:duration=24",
                    "-filter_complex", ";".join(parts), "-map", "[v]",
                    "-c:v", "libx264", "-g", "50", "-pix_fmt", "yuv420p",
                    str(src)], check=True)
    # every dissolve measured as the longest ramp the schema allows
    monkeypatch.setattr(AL, "refine_transition",
                        lambda p, a, b, c=None, timeout=120:
                        (0.5 * (a + b), False, (a - 1.0, b + 1.0)))
    edl = schemas.validate_edl(schemas.default_edl(26.0), 26.0).model_dump()
    ctx = Ctx(tmp_path, edl=edl, proxy=str(src))
    out = ft.match_grade(ctx, hero_t=4.0, to="angles")
    assert out.startswith("EDL"), out
    for w in ctx.writes[-1][0]["fx"]:
        n = round((w["end"] - w["start"]) * ft._fps(ctx))
        assert (w.get("ramp_in_f") or 0) + (w.get("ramp_out_f") or 0) < n, w
