"""#2745 (p6664 / p6665, a Plus payer): a two-camera recital. The index saw
3 shots in 9 minutes, so match_grade matched one hand-picked section with one
LUT; the brighter, greyer second angle and a dim stretch stayed. The angles
are now measured on the picture and each look is levelled to the hero."""
import shutil
import subprocess

import numpy as np
import pytest

import angle_level as AL
import schemas
from tools_ext import finish_tools as ft
from tests.test_w1e_tools import Ctx, uploads  # noqa: F401 - fixture

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")

# hero 0-12, second angle 12-20 (brighter, greyer), hero 20-26, dim 26-30
B_EQ = "eq=brightness=0.13:saturation=0.45:contrast=0.8"
D_EQ = "eq=brightness=-0.16"


def _recital(path):
    parts = ["[0:v]trim=0:12,setpts=PTS-STARTPTS[a]",
             f"[0:v]trim=12:20,setpts=PTS-STARTPTS,{B_EQ}[b]",
             "[0:v]trim=20:26,setpts=PTS-STARTPTS[c]",
             f"[0:v]trim=26:30,setpts=PTS-STARTPTS,{D_EQ}[d]",
             "[a][b][c][d]concat=n=4:v=1:a=0[v]"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=25:duration=30",
                    "-filter_complex", ";".join(parts), "-map", "[v]",
                    "-c:v", "libx264", "-g", "50", "-pix_fmt", "yuv420p",
                    str(path)], check=True)
    return str(path)


def test_looks_group_and_short_runs_join_their_neighbour():
    a, b = np.array([30, 50, 70, 20, 5, 10.]), np.array([45, 62, 78, 9, 2, 4.])
    vecs = [a] * 6 + [b] * 4 + [a + 0.5] + [a] * 5
    labels, _c = AL.group_looks(vecs)
    assert labels[0] == labels[-1] and labels[6] != labels[0]
    runs = AL.runs_of(labels, list(range(len(vecs))), 1.0, vecs)
    assert [r[0] for r in runs] == [labels[0], labels[6], labels[0]]
    # a one-sample blip is its neighbour's look
    blip = [a] * 6 + [b] + [a] * 6
    labels, _c = AL.group_looks(blip)
    assert len(AL.runs_of(labels, list(range(13)), 1.0, blip)) == 1


@needs_ffmpeg
def test_level_angles_measures_the_cuts_and_levels_each_look(
        tmp_path, uploads):   # noqa: F811
    src = _recital(tmp_path / "recital.mp4")
    edl = schemas.validate_edl(schemas.default_edl(30.0), 30.0).model_dump()
    edl["fx"] = [{"id": "gw1", "type": "grade_window", "stage": "world",
                  "start": 13.0, "end": 18.0,
                  "lut": {"asset_key": "generated/7/lut-old.cube",
                          "strength": 1.0, "origin": "match"},
                  "device": "grade_shot_match"}]
    ctx = Ctx(tmp_path, edl=edl, proxy=src)
    # hero inside the window: levelled, never refused
    out = ft.match_grade(ctx, hero_t=5.0)
    assert out.startswith("EDL"), out
    assert "REJECTED" not in out and "Replaced earlier shot matches: gw1" in out
    fx = ctx.writes[-1][0]["fx"]
    wins = sorted((w["start"], w["end"], w["lut"]["asset_key"]) for w in fx
                  if str(w.get("id")).startswith("gwa"))
    assert not any(w.get("id") == "gw1" for w in fx)
    # the second angle and the dim stretch, each on its own cut (a frame)
    assert len(wins) == 2, wins
    (b0, b1, kb), (d0, d1, kd) = wins
    # on the cut's first frame (25 fps: within half a frame)
    assert abs(b0 - 12.0) < 0.02 and abs(b1 - 20.0) < 0.02, wins
    assert abs(d0 - 26.0) < 0.02 and d1 >= 29.9, wins
    assert kb != kd
    # hard cuts get no ramps
    assert not any(w.get("ramp_in_f") for w in fx
                   if str(w.get("id")).startswith("gwa"))
    # the measured gap closes for both looks
    import re
    gaps = [(float(a), float(b)) for a, b in
            re.findall(r"gap ([\d.]+) -> ([\d.]+)", out)]
    assert len(gaps) == 2 and all(b < a / 3 for a, b in gaps), out
    # a second pass replaces, never stacks
    out2 = ft.match_grade(ctx, to="angles", hero_t=5.0)
    again = [w for w in ctx.writes[-1][0]["fx"]
             if str(w.get("id")).startswith("gwa")]
    assert len(again) == 2, out2


@needs_ffmpeg
def test_the_hero_defaults_to_the_longest_look(tmp_path, uploads):  # noqa: F811
    src = _recital(tmp_path / "recital.mp4")
    edl = schemas.validate_edl(schemas.default_edl(30.0), 30.0).model_dump()
    ctx = Ctx(tmp_path, edl=edl, proxy=src)
    out = ft.match_grade(ctx, to="angles")
    assert out.startswith("EDL"), out
    wins = [w for w in ctx.writes[-1][0]["fx"]
            if str(w.get("id")).startswith("gwa")]
    # the hero (0-12 + 20-26, 18 s) is untouched; 12-20 and 26-30 levelled
    assert all(w["start"] >= 11.9 and not (w["start"] < 20 and w["end"] > 21)
               for w in wins), wins


@needs_ffmpeg
def test_a_black_stretch_is_never_lifted(tmp_path, uploads):  # noqa: F811
    """p6665 replay: the black ending (luma p50 4) was levelled to grey."""
    path = tmp_path / "fade.mp4"
    parts = ["[0:v]trim=0:20,setpts=PTS-STARTPTS[a]",
             "[1:v]trim=0:6,setpts=PTS-STARTPTS[b]",
             "[a][b]concat=n=2:v=1:a=0[v]"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=25:duration=20", "-f", "lavfi",
                    "-i", "color=c=0x050505:s=320x180:r=25:d=6",
                    "-filter_complex", ";".join(parts), "-map", "[v]",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
                   check=True)
    edl = schemas.validate_edl(schemas.default_edl(26.0), 26.0).model_dump()
    ctx = Ctx(tmp_path, edl=edl, proxy=str(path))
    ctx.duration = 26.0
    out = ft.match_grade(ctx, to="angles", hero_t=5.0)
    assert "near black" in out, out
    assert not ctx.writes or not any(
        str(w.get("id")).startswith("gwa") for w in ctx.writes[-1][0]["fx"])
