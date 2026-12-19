"""#3356 (p6873, 19 Dec 2026): "remove the mouse cursor" on a phone recording.
The 8 sampled boxes of a moving pointer never overlapped, so each became its
own still region held about 1.75 s while the pointer moved on; seventeen
erases later it still showed. The sightings now seed a track on every frame
(template matching) and the repaint moves with the object, filled from recent
frames where it had moved off. Measured here on a synthetic recording against
its own clean background."""
import subprocess

import numpy as np
import pytest

import inpaint
import object_locate
from schemas import CleanRegion

W, H, FPS, DUR = 320, 480, 24, 4.0


def _pointer_at(t):
    """Top-left of a 14x20 pointer moving on a curve across the frame."""
    return int(30 + 230 * t / DUR), int(60 + 300 * (t / DUR) + 40 * np.sin(3 * t))


def _background():
    rng = np.random.default_rng(7)
    y, x = np.mgrid[0:H, 0:W]
    base = np.stack([(x * 0.6) % 255, (y * 0.4) % 255, ((x + y) * 0.3) % 255], -1)
    return np.clip(base + rng.normal(0, 6, base.shape), 0, 255).astype(np.uint8)


def _draw(frame, t):
    px, py = _pointer_at(t)
    for r in range(20):                                   # a white arrow head
        frame[py + r, px:px + max(2, 14 - abs(r - 10))] = (255, 255, 255)
    frame[py:py + 20, px] = (0, 0, 0)
    return frame


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    d = tmp_path_factory.mktemp("rec")
    path = str(d / "rec.mp4")
    bg = _background()
    enc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0", "-c:v", "libx264",
         "-crf", "12", "-pix_fmt", "yuv420p", path], stdin=subprocess.PIPE)
    for i in range(int(DUR * FPS)):
        enc.stdin.write(_draw(bg.copy(), i / FPS).tobytes())
    enc.stdin.close()
    assert enc.wait() == 0
    return path, bg, d


def _vision(prompt, frames, **_k):
    import json
    import re
    times = [float(x) for x in re.findall(r"t=([0-9.]+)s", prompt)]
    rows = []
    for i, t in enumerate(times):
        px, py = _pointer_at(t)
        rows.append({"frame": i + 1, "visible": True,
                     "box": [px / W, py / H, (px + 15) / W, (py + 21) / H]})
    return json.dumps({"frames": rows})


def _residue(path, bg, times, offset=0.0):
    """Mean |frame - clean background| inside the pointer's true box."""
    out = []
    for t in times:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{t - offset:.3f}", "-i", path,
             "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
            capture_output=True).stdout
        f = np.frombuffer(raw, np.uint8).reshape(H, W, 3)
        px, py = _pointer_at(t)
        sl = (slice(py, py + 20), slice(px, px + 14))
        out.append(float(np.abs(f[sl].astype(int) - bg[sl].astype(int)).mean()))
    return out


def test_a_moving_object_is_followed_and_gone_on_every_frame(recording):
    path, bg, d = recording
    regions, rep = object_locate.locate(path, "the mouse cursor", 0.0, DUR,
                                        str(d / "w"), vision=_vision)
    assert rep["followed"] is True and len(regions) == 1
    reg = regions[0]
    assert len(reg["track"]) >= 60                        # a box on every tracked frame
    CleanRegion(id="er1", **{k: v for k, v in reg.items() if k != "seen"})
    # the box at an unsampled moment sits on the pointer, sized to it
    t = 1.3
    row = min(reg["track"], key=lambda r: abs(r[0] - t))
    px, py = _pointer_at(row[0])
    assert row[1] * W <= px + 2 and (row[1] + row[3]) * W >= px + 12
    assert row[2] * H <= py + 2 and (row[2] + row[4]) * H >= py + 18
    assert row[3] < 0.12 and row[4] < 0.08                # not a union slab

    before = _residue(path, bg, [0.7, 1.3, 2.05, 2.9, 3.4])
    out = str(d / "patch.mp4")
    inpaint.build_patch(path, [reg], (0.0, DUR), out)
    after = _residue(out, bg, [0.7, 1.3, 2.05, 2.9, 3.4])
    assert min(before) > 60                               # the pointer is there
    print("RESIDUE before", [round(v, 1) for v in before], "after", [round(v, 1) for v in after])
    assert max(after) < 18, (before, after)               # and gone on every frame


def test_held_boxes_left_it_visible_between_samples():
    """The old shape of the same sightings: still boxes, the pointer between."""
    found = [(t, (_pointer_at(t)[0] / W, _pointer_at(t)[1] / H,
                  (_pointer_at(t)[0] + 15) / W, (_pointer_at(t)[1] + 21) / H))
             for t in object_locate.sample_times(0.0, DUR)]
    assert object_locate.moving(found)
    held = object_locate.tracks(found, 0.0, DUR)
    assert len(held) == 8 and all("track" not in r for r in held)


def test_the_erase_measures_inside_the_moving_box(recording):
    path, bg, d = recording
    regions, _rep = object_locate.locate(path, "the mouse cursor", 0.0, DUR,
                                         str(d / "w2"), vision=_vision)
    out = str(d / "patch2.mp4")
    inpaint.build_patch(path, regions, (0.0, DUR), out)
    before, after, metric = inpaint.erase_measure(path, out, regions)
    assert metric == ["pattern on the object's track"]
    assert after[0] <= max(1.5, before[0] * 0.35), after
