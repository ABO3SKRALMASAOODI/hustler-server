"""p6933 (replay q1225-c23, 25 Dec 2026): "Remove the water mark". The erase
repainted the mark over the whole source, yet it read clearly at 8.7-15.3 s
of the film: the first cut plays part of the upload as an INSERT whose key
is the original's own (`originals/<project>/...`, like p6966's spine0), and
patches were overlaid on the main track's input only. Inserts of the main
upload now get the repaint over their own source seconds, and the stitched
preview counts their seconds as changed by the patch."""
import os
import subprocess

import numpy as np
import pytest

import inpaint
import schemas
import stitch
from renderer import render_edl
from timeline import Timeline

REG = [{"id": "er1", "x": 0.25, "y": 0.33, "w": 0.5, "h": 0.22, "fill": "box"}]


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("mains"))
    src = os.path.join(d, "src.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", "color=c=0x2244AA:size=320x180:rate=30:duration=8",
         "-f", "lavfi", "-i", "sine=frequency=200:duration=8",
         "-vf", "drawbox=x=80:y=60:w=160:h=40:color=white:t=fill",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", src], check=True)
    patch = os.path.join(d, "patch.mp4")
    stats = inpaint.build_patch(src, REG, (0.0, 8.0), patch)
    return d, src, patch, stats


def _box(path, t):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1",
                        "-vf", "scale=320:180,crop=140:30:90:65,format=gray", "-f", "rawvideo",
                        "-"], capture_output=True)
    a = np.frombuffer(r.stdout, np.uint8)
    return float(a.mean()) if a.size else -1.0


def _edl(stats):
    edl = schemas.default_edl(8.0)
    edl["keep"] = [[0.0, 3.0]]
    edl["inserts"] = [{"id": "spine0", "asset_key": "originals/1/src.mp4", "kind": "video",
                       "at_output_s": 3.0, "duration_s": 2.0, "source_start_s": 5.0}]
    edl["patches"] = [{"id": "pa1", "asset_key": "patches/1/p.mp4", "fp": "testfp",
                       "src_start": stats["src_start"], "src_end": stats["src_end"],
                       "regions": REG}]
    return edl


def test_an_insert_of_the_upload_is_repainted_too(clip):
    d, src, patch, stats = clip
    idx = {"video": {"duration": 8.0, "width": 320, "height": 180, "fps": 30.0},
           "words": [], "sentences": [], "silences": []}
    out = os.path.join(d, "out.mp4")
    render_edl(_edl(stats), idx, src, out, d, preview=True, patch_locals={"pa1": patch},
               asset_locals={"originals/1/src.mp4": src})
    main_t, ins_t, mark = _box(out, 1.5), _box(out, 4.0), _box(src, 5.5)
    print("box brightness: upload", mark, "main track", main_t, "insert", ins_t)
    assert mark > 230                                 # the mark is in the upload there
    assert main_t < mark - 60                         # main track repainted (as before)
    assert abs(ins_t - main_t) < 15, (main_t, ins_t)  # and the insert of the same upload


def test_another_clip_is_left_alone(clip):
    import main_inserts
    d, src, patch, stats = clip
    item = {"id": "b1", "asset_key": "uploads/1/other.mp4", "kind": "video",
            "at_output_s": 3.0, "duration_s": 2.0, "source_start_s": 5.0}
    out, extra = main_inserts.patch_main_inserts(
        [item], _edl(stats)["patches"], {"pa1": patch}, 8.0, lambda k, n: src,
        lambda p: {"duration": 8.0}, d)
    assert out == [item] and extra == {}


def test_the_stitch_counts_the_inserts_seconds_as_changed(clip):
    _d, _src, _patch, stats = clip
    edl = _edl(stats)
    tl = Timeline(edl["keep"], edl["inserts"], [])
    spans = [(a, b) for a, b, k in stitch._item_windows(edl, tl, 5.0) if k == "patch"]
    assert any(a <= 3.05 and b >= 4.95 for a, b in spans), spans
