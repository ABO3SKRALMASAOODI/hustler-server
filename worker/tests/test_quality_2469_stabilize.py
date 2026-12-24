"""#2469 (p6589, 5 Dec 2026): "make it not as shaky throughout" on walking
handheld footage. The stabilize pass was single-pass deshake, which made the
shakiest stretch shakier (1.78 -> 2.04 px per frame), so the ask could only
end not done. stabilize_video now measures a two-pass stabilizer (vidstab:
the camera path of every frame, smoothed, each frame moved onto it) and the
renderer renders from a steadied copy of the source made once and stored.
"""
import os
import shutil
import subprocess

import pytest

import schemas
import steady_source
from tests.test_steady_and_meme_tools import _Ctx, _clip

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_vidstab = pytest.mark.skipif(
    not (HAVE_FFMPEG and steady_source.available()),
    reason="no ffmpeg with libvidstab")

# a walk: a steady drift (intended) plus a fast wobble (shake)
WALK = ("crop=300:300:20+0.8*n+10*sin(n*1.9)+6*sin(n*1.1):"
        "50+9*cos(n*1.5)+5*sin(n*2.7)")


@needs_vidstab
def test_two_pass_stabilizer_is_measured_and_written(tmp_path):
    from tools_ext import steady_tools
    src = _clip(str(tmp_path / "walk.mp4"), WALK, dur=5.0)
    ctx = _Ctx(str(tmp_path), src, duration=5.0)
    out = steady_tools.stabilize_video(ctx)
    assert out.startswith("EDL v"), out
    st = ctx.written["effects"]["stylize"]
    assert len(st) == 1 and st[0]["method"] == "vidstab", st
    assert st[0]["smoothing_s"] == steady_source.smoothing_seconds(
        st[0]["intensity"])
    import re
    b, a = (float(x) for x in re.search(
        r"camera shake ([0-9.]+) px per frame before, ([0-9.]+) px after",
        out).groups())
    assert b > 5 and a < b / 2, out
    assert "two-pass stabilizer" in out
    # nothing left behind in the workdir
    assert not [p for p in os.listdir(tmp_path) if p.startswith("steady_")]


@needs_vidstab
def test_a_second_call_replaces_the_pass(tmp_path):
    from tools_ext import steady_tools
    src = _clip(str(tmp_path / "walk.mp4"), WALK, dur=5.0)
    ctx = _Ctx(str(tmp_path), src, duration=5.0)
    steady_tools.stabilize_video(ctx, 0.2)
    steady_tools.stabilize_video(ctx, 1.0)
    st = ctx.written["effects"]["stylize"]
    assert [s["kind"] for s in st] == ["stabilize"]


def test_older_stylize_items_dump_without_new_keys():
    edl = schemas.validate_edl({"keep": [[0, 4]], "effects": {"stylize": [
        {"id": "g1", "kind": "grain", "intensity": 0.3}]}}, 4).model_dump()
    item = edl["effects"]["stylize"][0]
    assert "method" not in item and "smoothing_s" not in item
    edl = schemas.validate_edl({"keep": [[0, 4]], "effects": {"stylize": [
        {"id": "st1", "kind": "stabilize", "intensity": 0.5,
         "method": "vidstab", "smoothing_s": 0.875}]}}, 4).model_dump()
    item = edl["effects"]["stylize"][0]
    assert item["method"] == "vidstab" and item["smoothing_s"] == 0.875
    assert steady_source.edl_pass(edl)["id"] == "st1"


def _graph(stylize):
    from tests.test_stylize_quality import _graph as g
    return g(stylize)


def test_renderer_skips_the_in_graph_pass_only_on_a_steadied_source():
    import renderer
    item = {"id": "st1", "kind": "stabilize", "intensity": 0.5,
            "method": "vidstab", "smoothing_s": 0.875}
    # the steadied copy could not be made: deshake steadies this render
    assert "deshake=" in _graph([item])
    tok = renderer._STEADY_SOURCE.set(True)
    try:
        assert "deshake=" not in _graph([item])
        # an older deshake entry still renders as it always did
        assert "deshake=" in _graph([{"id": "st1", "kind": "stabilize",
                                      "intensity": 0.5}])
    finally:
        renderer._STEADY_SOURCE.reset(tok)


def _probe(path, entries):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", entries,
                        "-of", "csv=p=0", path], capture_output=True,
                       text=True, check=True)
    return r.stdout.split()


class _Store:
    def __init__(self):
        self.objs = {}

    def exists(self, key):
        return key in self.objs

    def download_to(self, key, path):
        shutil.copyfile(self.objs[key], path)

    def upload_file(self, path, key, content_type):
        keep = path + ".stored"
        shutil.copyfile(path, keep)
        self.objs[key] = keep


@needs_vidstab
def test_steadied_copy_keeps_the_clock_and_is_made_once(tmp_path):
    src = str(tmp_path / "walk.mp4")
    _clip(src, WALK, dur=4.0)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-f", "lavfi",
                    "-i", "sine=f=440:d=4", "-shortest", "-c:v", "copy",
                    "-c:a", "aac", str(tmp_path / "av.mp4")], check=True)
    src = str(tmp_path / "av.mp4")
    store = _Store()
    w1 = tmp_path / "r1"
    w1.mkdir()
    out = steady_source.materialize(src, "k/src.mp4", 0.5, str(w1),
                                    storage=store)
    assert len(store.objs) == 1
    a = _probe(src, "format=duration")
    b = _probe(out, "format=duration")
    assert abs(float(a[0]) - float(b[0])) < 0.05
    assert _probe(out, "stream=codec_type") == ["video", "audio"]
    assert not (w1 / "steady_work").exists()
    # the next render fetches it instead of making it again
    w2 = tmp_path / "r2"
    w2.mkdir()
    calls = []
    real = steady_source.make_steady
    steady_source.make_steady = lambda *a, **k: calls.append(a)
    try:
        out2 = steady_source.materialize(src, "k/src.mp4", 0.5, str(w2),
                                         storage=store)
    finally:
        steady_source.make_steady = real
    assert not calls and os.path.getsize(out2) == os.path.getsize(out)


def test_faster_sources_are_measured_and_steadied_at_the_proxy_rate():
    assert steady_source.rate_vf(240) == "fps=60,"
    assert steady_source.rate_vf(59.94) == ""
    assert steady_source.smoothing_frames(0.5, 60) == 30
    assert steady_source.smoothing_seconds(0.5) == 0.875
