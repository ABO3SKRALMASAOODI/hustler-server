"""p6730 (#2897): a background swap over a screen recording (no person)
turned the whole film into the gradient and reported success. When the
measured person matte is empty over the window, the picture itself is the
subject: it sits as a screen inside the asked background."""
import os
import shutil
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import w1b_probe                                              # noqa: E402
import w1b_support                                            # noqa: E402

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="needs ffmpeg")

W, H = 270, 480
DUR = 6.0


def _case(work, name, fx, windows):
    return {"name": name, "src": work["src"], "src_fps": 25.0,
            "idx": {"words": [], "silences": [], "sentences": [],
                    "video": {"duration": DUR, "fps": 25.0, "width": 640,
                              "height": 360}},
            "edl": {"keep": [[0.0, DUR]], "captions": {"enabled": False},
                    "frame": {"ratio": "9:16"}, "fx": fx},
            "matte": work["mask"], "matte_windows": windows,
            "asset_locals": {}, "dump_frames": [60]}


@pytest.fixture(scope="module")
def res(tmp_path_factory):
    d = tmp_path_factory.mktemp("q2897")
    src, mask = w1b_support.make_subject_source(str(d / "src.mp4"),
                                                str(d / "mask.mkv"), dur=DUR)
    work = {"src": src, "mask": mask}
    bg = [{"id": "bg1", "type": "background", "stage": "world",
           "start": 2.0, "end": 2.8, "kind": "solid", "colour": "#204060"}]
    empty = [{"t0": 0.0, "t1": DUR, "status": "ready", "coverage": 0.0}]
    person = [{"t0": 0.0, "t1": DUR, "status": "ready", "coverage": 0.21}]
    return w1b_probe.run([_case(work, "base", [], empty),
                          _case(work, "empty", bg, empty),
                          _case(work, "person", bg, person)],
                         str(d / "out"))


def _y(r):
    return w1b_probe.yuv(r["dumps"]["60"], W, H)[0]


def test_an_empty_matte_frames_the_picture_inside_the_background(res):
    r = res["empty"]
    assert r["error"] is None, r["error"]
    rung = r["report"][0]
    assert rung["rung"] == "reduced"
    assert "no person" in rung["reason"]
    y, base = _y(r), _y(res["base"])
    # the border is the asked colour (#204060: luma ~ 57)
    edge = np.concatenate([y[:20].ravel(), y[-20:].ravel()])
    assert abs(float(np.median(edge)) - 57) < 12
    # the middle is still the film's picture (scaled), not the colour
    mid = y[H // 2 - 40:H // 2 + 40, W // 2 - 40:W // 2 + 40]
    assert abs(float(np.median(mid)) - 57) > 12
    assert np.abs(mid - base[H // 2 - 40:H // 2 + 40,
                             W // 2 - 40:W // 2 + 40]).mean() < 60


def test_a_measured_person_keeps_the_cut_out_swap(res):
    r = res["person"]
    assert r["error"] is None, r["error"]
    assert r["report"][0]["rung"] == "full"


def test_the_tool_says_it_frames_the_picture(monkeypatch):
    import agent_tools
    from tools_ext import subject_tools
    monkeypatch.setattr(agent_tools, "_program_matte_request",
                        lambda ctx, edl, a, b: {"status": "ready",
                                                "coverage": 0.0,
                                                "coverage_peak": 0.001})
    note = subject_tools._empty_matte_note(None, {}, 0.0, 5.0)
    assert "No person" in note and "screen" in note
    monkeypatch.setattr(agent_tools, "_program_matte_request",
                        lambda ctx, edl, a, b: {"status": "ready",
                                                "coverage": 0.1,
                                                "coverage_peak": 0.3})
    assert subject_tools._empty_matte_note(None, {}, 0.0, 5.0) == ""
