"""#2069 / #77 (p6967, 29 Dec 2026): "remove the little boy in the center" on a
43.8 s handheld shot of a dance class. Both erases stored ONE still rectangle
for the whole clip and filled it from its surroundings: a grey column, and
the boy walked out of it. The tool answered success twice.

Now the object is followed on every frame (dense sightings, a second look
with its own picture, optical flow between sightings) and each frame's hole
is filled from neighbouring frames ALIGNED to it by the background's motion.
Measured here on a synthetic panning shot against its true background."""
import json
import re
import subprocess

import numpy as np
import pytest

import inpaint
import object_locate
from tools_ext import version_tools

W, H, FPS, DUR = 320, 240, 24, 4.0
OW, OH = 36, 90


def _world():
    """A textured scene wider than the frame (the camera pans over it)."""
    rng = np.random.default_rng(3)
    img = np.full((H, 900, 3), 90, np.uint8)
    for _ in range(260):
        x, y = int(rng.integers(0, 880)), int(rng.integers(0, H - 20))
        w, h = int(rng.integers(8, 40)), int(rng.integers(8, 40))
        img[y:y + h, x:x + w] = rng.integers(20, 235, 3)
    img = np.clip(img.astype(int) + rng.normal(0, 4, img.shape), 0, 255)
    return img.astype(np.uint8)


def _cam(t):
    return int(round(40 * t))                      # pans 40 px a second


def _obj(t):
    """Screen top-left of the object: it crosses the frame faster than the pan."""
    return int(round(60 + 45 * t)), int(round(100 + 10 * np.sin(2 * t)))


def _bg(world, t):
    c = _cam(t)
    return world[:, c:c + W].copy()


def _frame(world, t):
    f = _bg(world, t)
    x, y = _obj(t)
    f[y:y + OH, x:x + OW] = (30, 30, 200)
    f[y + 10:y + 20, x:x + OW] = (240, 240, 240)   # stripes: a printed shirt
    f[y + 40:y + 48, x:x + OW] = (240, 240, 240)
    return f


@pytest.fixture(scope="module")
def shot(tmp_path_factory):
    d = tmp_path_factory.mktemp("pan")
    path = str(d / "pan.mp4")
    world = _world()
    enc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0", "-c:v", "libx264",
         "-crf", "12", "-pix_fmt", "yuv420p", path], stdin=subprocess.PIPE)
    for i in range(int(DUR * FPS)):
        enc.stdin.write(_frame(world, i / FPS).tobytes())
    enc.stdin.close()
    assert enc.wait() == 0
    return path, world, d


def _times(prompt):
    return [float(x) for x in re.findall(r"t=([0-9.]+)s", prompt)]


def _vision(prompt, frames, **_k):
    rows = []
    for i, t in enumerate(_times(prompt)):
        x, y = _obj(t)
        rows.append({"frame": i + 1, "visible": True,
                     "box": [x / W, y / H, (x + OW) / W, (y + OH) / H]})
    return json.dumps({"frames": rows})


def _err(path, world, times, offset=0.0):
    """Mean |frame - true background| inside the object's true box."""
    out = []
    for t in times:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{t - offset:.3f}", "-i", path,
             "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
            capture_output=True).stdout
        f = np.frombuffer(raw, np.uint8).reshape(H, W, 3)
        x, y = _obj(t)
        sl = (slice(y, y + OH), slice(x, x + OW))
        out.append(float(np.abs(f[sl].astype(int) - _bg(world, t)[sl].astype(int)).mean()))
    return out


MOMENTS = [0.6, 1.3, 2.0, 2.7, 3.3]


def test_the_object_is_gone_and_the_background_comes_back_while_the_camera_pans(shot):
    path, world, d = shot
    regions, rep = object_locate.locate(path, "the person in the striped shirt", 0.0, DUR,
                                        str(d / "w"), vision=_vision)
    assert rep["followed"] is True and len(regions) == 1
    reg = regions[0]
    assert len(reg["track"]) >= 80                        # a box on every tracked frame
    before = _err(path, world, MOMENTS)
    out = str(d / "patch.mp4")
    stats = inpaint.build_patch(path, [dict(reg, id="er1")], (0.0, DUR), out,
                                repaint=inpaint.REPAINT_VERSION)
    after = _err(out, world, MOMENTS)
    print("ERR before", [round(v, 1) for v in before], "after", [round(v, 1) for v in after],
          "aligned", stats.get("aligned_fill_pct"))
    assert min(before) > 60                               # the object is there
    # the hole shows the scene that was behind it, not a smear of its edges
    assert max(after) < 14, (before, after)
    assert stats["aligned_fill_pct"] > 80


def test_a_still_union_box_cannot_bring_the_background_back(shot):
    """What p6967 got: one rectangle over the whole clip, filled from around it."""
    path, world, d = shot
    found = [(t, (_obj(t)[0] / W, _obj(t)[1] / H, (_obj(t)[0] + OW) / W, (_obj(t)[1] + OH) / H))
             for t in object_locate.sample_times(0.0, DUR, 8)]
    held = object_locate.tracks(found, 0.0, DUR)
    out = str(d / "held.mp4")
    inpaint.build_patch(path, [dict(r, id=f"er{i}") for i, r in enumerate(held)], (0.0, DUR),
                        out, repaint=inpaint.REPAINT_VERSION)
    assert max(_err(out, world, MOMENTS)) > 20


def test_a_missed_look_is_looked_at_again_with_the_objects_own_picture(shot):
    path, _world_, d = shot
    calls = []

    def vision(prompt, frames, **k):
        calls.append(len(frames))
        if "FIRST image is not a frame" in prompt:
            return _vision(prompt, frames[1:])
        # the first look misses the object on every other frame
        rows = json.loads(_vision(prompt, frames))["frames"]
        for r in rows[1::2]:
            r["visible"], r["box"] = False, None
        return json.dumps({"frames": rows})

    regions, rep = object_locate.locate(path, "the person", 0.0, DUR, str(d / "w3"),
                                        vision=vision)
    assert all(b is not None for _t, b in rep["all"])
    assert len(calls) >= 2


def test_samples_are_dense_on_a_long_clip():
    assert object_locate.samples_for(0.0, 43.8) == 58
    assert object_locate.samples_for(0.0, 4.0) == 8


def test_a_short_miss_between_two_near_sightings_is_bridged():
    b = (0.4, 0.3, 0.5, 0.7)
    rows = [(1.0, b), (2.0, None), (3.0, (0.42, 0.3, 0.52, 0.7)), (4.0, None), (5.0, None),
            (6.0, None), (7.0, b)]
    out = object_locate.bridge(rows)
    assert [t for t, _b in out] == [1.0, 3.0, 4.0, 5.0, 6.0, 7.0]


def test_residue_widens_the_track_where_it_still_showed():
    rows = [[1.0, 0.40, 0.30, 0.10, 0.40]]
    merged = object_locate.merge_residue([(1.0, (0.4, 0.3, 0.5, 0.7))], rows,
                                         [(1.0, (0.48, 0.30, 0.56, 0.72))])
    (_t, box), = merged
    assert box[2] >= 0.56 and box[0] <= 0.40


def test_the_history_says_which_version_held_the_erase():
    v3 = {"keep": [[0, 43.8]], "patches": []}
    v4 = {"keep": [[0, 43.8]], "patches": [{"id": "pa2", "regions": [
        {"id": "er2", "x": 0.374, "y": 0.282, "w": 0.147, "h": 0.563, "fill": "box",
         "start": 0, "end": 43.82}]}]}
    v5 = dict(v3)
    lines = version_tools.history_lines([
        {"version": 5, "created_by": "agent", "json": v5},
        {"version": 4, "created_by": "agent", "json": v4},
        {"version": 3, "created_by": "agent", "json": v3}])
    assert lines[1].startswith("v4 (agent): +patch pa2 (object box x 0.37")
    assert "-patch pa2" in lines[0]


def test_restore_says_how_to_go_back():
    class DB:
        def run(self, fn, *a):
            if fn.__name__ == "get_edl_version":
                return {"version": a[1], "json": {"keep": [[0, 1]], "v": a[1]}}
            return []

    class Ctx:
        project_id = 1
        db = DB()
        job = {"id": 9}

        def latest_edl(self):
            return {"version": 5, "json": {"keep": [[0, 1]], "v": 5}}

        def write_edl(self, edl, what):
            return "EDL v6 saved"

    out = version_tools.restore_version(Ctx(), version=4)
    assert "restore_version(version=5) puts it back" in out
    spec = version_tools.TOOL_SPECS["restore_version"][1]
    assert "never ask first" in spec


def test_a_repaired_track_is_a_new_patch_clip():
    from schemas import patch_fingerprint
    base = {"x": 0.3, "y": 0.2, "w": 0.3, "h": 0.7, "start": 0, "end": 43.8, "fill": "box"}
    a = patch_fingerprint("sha", [dict(base, track=[[0.0, 0.3, 0.2, 0.1, 0.6]])], (0, 43.8))
    b = patch_fingerprint("sha", [dict(base, track=[[0.0, 0.35, 0.2, 0.1, 0.6]])], (0, 43.8))
    plain = patch_fingerprint("sha", [base], (0, 43.8))
    assert a != b and plain not in (a, b)
