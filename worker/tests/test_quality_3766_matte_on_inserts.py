"""#3766 P0 (p6966, Plus, 29 Dec 2026): the background swap blanked the man
in the opening shot (8 flat #121212 frames at 1.00-1.23 s). That shot was an
INSERT of his own upload (spine0, originals/<project>/..., from 2.91 s); the
person matte was measured on main-track footage only and an insert's matte
block was black, so the new background covered the whole insert.

Now an insert that plays the main upload carries the source matte at its own
seconds (measured too: program_to_source(main_inserts=True)), and an insert
of another clip (no matte can exist there) keeps its picture."""
import os
import shutil
import subprocess
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import matte_track                                            # noqa: E402
import w1b_probe                                              # noqa: E402
import w1b_support                                            # noqa: E402
from timeline import Timeline                                 # noqa: E402

W, H = 270, 480
DUR, FPS = 6.0, 25.0
COLOUR = "#204060"


def _ins(key, src_s=2.0):
    return [{"id": "spine0", "asset_key": key, "kind": "video", "at_output_s": 2.0,
             "duration_s": 1.0, "source_start_s": src_s}]


def test_the_matte_is_asked_for_on_an_insert_of_the_upload():
    tl = Timeline([[0.0, 2.0], [3.0, 6.0]], _ins("originals/1/src.mp4"), [])
    assert matte_track.program_to_source(tl, 2.0, 3.0) == []          # unchanged default
    got = matte_track.program_to_source(tl, 2.0, 3.0, main_inserts=True)
    assert got == [(2.0, 3.0)], got
    tl2 = Timeline([[0.0, 2.0], [3.0, 6.0]], _ins("uploads/1/other.mp4"), [])
    assert matte_track.program_to_source(tl2, 2.0, 3.0, main_inserts=True) == []
    assert matte_track.other_insert_windows(tl2) == [(2.0, 3.0)]


@pytest.fixture(scope="module")
def res(tmp_path_factory):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("needs ffmpeg")
    d = tmp_path_factory.mktemp("m3766")
    src, mask = w1b_support.make_subject_source(str(d / "src.mp4"), str(d / "mask.mkv"),
                                                dur=DUR)
    other = str(d / "other.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=25:duration=6", "-f", "lavfi", "-i",
                    "sine=frequency=220:duration=6", "-c:v", "libx264", "-pix_fmt",
                    "yuv420p", "-c:a", "aac", "-shortest", other], check=True)
    bg = [{"id": "bg1", "type": "background", "stage": "world", "start": 0.0,
           "end": 5.0, "kind": "solid", "colour": COLOUR}]
    full = [{"t0": 0.0, "t1": DUR, "status": "ready", "coverage": 0.2,
             "coverage_peak": 0.3}]

    def case(name, key, fx):
        return {"name": name, "src": src, "src_fps": FPS,
                "idx": {"words": [], "silences": [], "sentences": [],
                        "video": {"duration": DUR, "fps": FPS, "width": 640, "height": 360}},
                "edl": {"keep": [[0.0, 2.0], [3.0, DUR]], "captions": {"enabled": False},
                        "frame": {"ratio": "9:16"}, "fx": fx, "inserts": _ins(key)},
                "matte": mask, "matte_windows": full,
                "asset_locals": {"originals/1/src.mp4": src, "uploads/1/other.mp4": other},
                "dump_frames": [62]}                       # 2.5 s: inside the insert
    return w1b_probe.run([case("obase", "uploads/1/other.mp4", []),
                          case("other", "uploads/1/other.mp4", bg)], str(d / "out"))


def _y(r):
    assert r["error"] is None, r["error"]
    return w1b_probe.yuv(r["dumps"]["62"], W, H)[0]


def test_a_repainted_or_sped_insert_maps_to_its_own_source_seconds():
    """main_inserts re-points a repainted insert at its window clip; the
    matte still reads the upload's seconds it was cut from, at its rate."""
    ins = [{"id": "spine0", "asset_key": "patched-insert/ab.mp4", "kind": "video",
            "at_output_s": 2.0, "duration_s": 1.0, "source_start_s": 0.5, "rate": 2.0,
            "main_src_key": "originals/1/src.mp4", "main_src_start_s": 2.91}]
    tl = Timeline([[0.0, 2.0], [3.0, 6.0]], ins, [])
    (a, b, ss, rate, _it), = matte_track.main_insert_windows(tl)
    assert (a, b, ss, rate) == (2.0, 3.0, 2.91, 2.0)
    assert matte_track.program_to_source(tl, 2.5, 3.0, main_inserts=True) == [(3.91, 4.91)]


def test_an_insert_of_another_clip_keeps_its_picture(res):
    y, base = _y(res["other"]), _y(res["obase"])
    assert np.abs(y.astype(float) - base.astype(float)).mean() < 6
    rows = res["other"]["report"]
    assert any("picture is kept" in (r.get("reason") or "") for r in rows), rows
