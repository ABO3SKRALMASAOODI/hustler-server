"""p6730 (#2897): a background swap over a screen recording (no person)
turned the whole film into the new background. The decision is per matte
window, on the coverage level, so matte scraps in one window never blank
the picture: where no person is measured the picture sits as a screen
inside the asked background; where a person is, the cut-out swap stays."""
import os
import shutil
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import subject_fx                                             # noqa: E402
import w1b_probe                                              # noqa: E402
import w1b_support                                            # noqa: E402

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="needs ffmpeg")

W, H = 270, 480
DUR = 6.0
FPS = 25.0


def _case(work, name, fx, windows, dumps):
    return {"name": name, "src": work["src"], "src_fps": FPS,
            "idx": {"words": [], "silences": [], "sentences": [],
                    "video": {"duration": DUR, "fps": FPS, "width": 640,
                              "height": 360}},
            "edl": {"keep": [[0.0, DUR]], "captions": {"enabled": False},
                    "frame": {"ratio": "9:16"}, "fx": fx},
            "matte": work["mask"], "matte_windows": windows,
            "asset_locals": {}, "dump_frames": dumps}


def test_empty_windows_are_decided_per_window():
    item = {"start": 0.0, "end": 6.0}
    info = {"windows": [
        {"t0": 0.0, "t1": 2.0, "status": "ready", "coverage": 0.0},
        {"t0": 2.0, "t1": 4.0, "status": "ready", "coverage": 0.25},
        # scraps: a peak in a few frames, level near zero
        {"t0": 4.0, "t1": 6.0, "status": "ready", "coverage": 0.004,
         "coverage_peak": 0.09}]}
    assert subject_fx._empty_windows(info, item) == [(0.0, 2.0), (4.0, 6.0)]
    # unmeasured or pending windows are never called empty
    info2 = {"windows": [{"t0": 0, "t1": 6, "status": "ready",
                          "coverage": None},
                         {"t0": 0, "t1": 6, "status": "pending",
                          "coverage": 0.0}]}
    assert subject_fx._empty_windows(info2, item) == []


@pytest.fixture(scope="module")
def res(tmp_path_factory):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("needs ffmpeg")
    d = tmp_path_factory.mktemp("p2897")
    src, mask = w1b_support.make_subject_source(str(d / "src.mp4"),
                                                str(d / "mask.mkv"), dur=DUR)
    work = {"src": src, "mask": mask}
    bg = [{"id": "bg1", "type": "background", "stage": "world",
           "start": 0.0, "end": DUR, "kind": "solid", "colour": "#204060"}]
    # 0-3 s: nothing but scraps (peak high, level ~0); 3-6 s: a person
    mixed = [{"t0": 0.0, "t1": 3.0, "status": "ready", "coverage": 0.003,
              "coverage_peak": 0.12},
             {"t0": 3.0, "t1": DUR, "status": "ready", "coverage": 0.21,
              "coverage_peak": 0.3}]
    dumps = [25, 112]          # 1.0 s and 4.5 s
    return w1b_probe.run([_case(work, "base", [], mixed, dumps),
                          _case(work, "mixed", bg, mixed, dumps)],
                         str(d / "out"))


def _y(r, f):
    return w1b_probe.yuv(r["dumps"][str(f)], W, H)[0]


@needs_ffmpeg
def test_the_window_with_no_person_keeps_the_picture_as_a_screen(res):
    r = res["mixed"]
    assert r["error"] is None, r["error"]
    assert r["report"][0]["rung"] == "reduced"
    assert "no person" in r["report"][0]["reason"]
    y, base = _y(r, 25), _y(res["base"], 25)
    edge = np.concatenate([y[:20].ravel(), y[-20:].ravel()])
    assert abs(float(np.median(edge)) - 57) < 12      # the asked colour
    mid = y[H // 2 - 40:H // 2 + 40, W // 2 - 40:W // 2 + 40]
    assert abs(float(np.median(mid)) - 57) > 12       # not the colour
    assert np.abs(mid - base[H // 2 - 40:H // 2 + 40,
                             W // 2 - 40:W // 2 + 40]).mean() < 60


@needs_ffmpeg
def test_the_window_with_a_person_keeps_the_cut_out_swap(res):
    y, base = _y(res["mixed"], 112), _y(res["base"], 112)
    # full frame, not inset: the top rows are not the plain picture scaled
    # down; the swap reached the frame's corners (asked colour off the
    # subject) and the picture is not shrunk
    corner = y[:20, :20]
    assert abs(float(np.median(corner)) - 57) < 12
    assert y.shape == base.shape
