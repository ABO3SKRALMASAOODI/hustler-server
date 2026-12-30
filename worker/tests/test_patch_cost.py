"""#842 (p6967): an erase over a 44 s film showed nothing for 158 s, then its
preview spent 190 s more on the full-size twin. The repaint blurred with
361-tap kernels, and the twin decoded and re-encoded whole 1080p frames around
a small box."""
import os
import subprocess
import sys

import cv2
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import inpaint  # noqa: E402
import renderer  # noqa: E402
import schemas  # noqa: E402

W, H = 1280, 720
REG = [{"id": "er1", "x": 0.374, "y": 0.282, "w": 0.147, "h": 0.4,
        "fill": "box", "start": 0.5, "end": 1.5}]


def _exact_membrane(band, m, levels=(3, 8, 20, 45)):
    """The same fill with every blur at full size."""
    known = (~m).astype(np.float32)
    img, est = band.astype(np.float32), None
    for s in reversed(levels):
        num = cv2.GaussianBlur(img * known[..., None], (0, 0), s)
        den = cv2.GaussianBlur(known, (0, 0), s)[..., None]
        cur = num / np.maximum(den, 1e-6)
        wgt = np.clip(den / 0.5, 0.0, 1.0)
        est = cur if est is None else cur * wgt + est * (1.0 - wgt)
    return np.where(m[..., None], np.clip(est, 0, 255), band).astype(np.uint8)


@pytest.mark.parametrize("w,h", [(134, 399), (67, 200), (400, 60)])
def test_the_cheap_fill_is_the_same_picture(w, h):
    rng = np.random.default_rng(1)
    band = cv2.resize(rng.integers(20, 235, (8, 6, 3)).astype(np.uint8),
                      (w + 26, h + 80), interpolation=cv2.INTER_CUBIC)
    m = np.zeros(band.shape[:2], bool)
    m[40:40 + h, 13:13 + w] = True
    cache = {}
    first = inpaint._membrane(band, m, cache=cache)
    again = inpaint._membrane(band, m, cache=cache)
    assert np.array_equal(first, again)
    assert np.array_equal(first[~m], band[~m])
    if band.shape[0] * band.shape[1] <= inpaint.MEMBRANE_PX:
        diff = np.abs(first.astype(int) - _exact_membrane(band, m).astype(int))[m]
        assert diff.mean() < 1.5 and diff.max() <= 8


def test_a_moved_hole_is_not_filled_with_the_old_weights():
    band = np.full((120, 200, 3), 90, np.uint8)
    band[:, 100:] = 180
    cache, holes = {}, []
    for x in (20, 150):
        m = np.zeros((120, 200), bool)
        m[40:80, x:x + 30] = True
        holes.append(inpaint._membrane(band, m, cache=cache)[60, x + 15, 0])
        assert holes[-1] == inpaint._membrane(band, m)[60, x + 15, 0]
    assert abs(int(holes[0]) - 90) <= 6 and abs(int(holes[1]) - 180) <= 6


@pytest.fixture(scope="module")
def films(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("patchcost"))
    src = os.path.join(d, "src.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         f"testsrc2=s={W}x{H}:r=30:d=2", "-f", "lavfi", "-i", "sine=d=2",
         "-vf", "gblur=3", "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p",
         "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
         "-shortest", src], check=True)
    index = {"video": {"duration": 2.0, "width": W, "height": H, "fps": 30.0},
             "words": [], "sentences": [], "silences": []}
    out = {"src": src}
    for name in ("none", "whole", "crop"):
        edl, local = schemas.default_edl(2.0), None
        if name != "none":
            local = os.path.join(d, f"{name}.mp4")
            out[name + "_stats"] = inpaint.build_patch(
                src, REG, (0.5, 1.5), local, crf=18, repaint=2, crop=name == "crop")
            edl["patches"] = [{"id": "pa1", "asset_key": "x", "fp": "f",
                               "src_start": 0.5, "src_end": 1.5, "regions": REG}]
        out[name + "_clip"] = local
        out[name] = os.path.join(d, f"film_{name}.mp4")
        renderer.render_edl(edl, index, src, out[name], d, preview=False,
                            patch_locals={"pa1": local} if local else {})
    return out


def _frame(path, t):
    info = renderer.media.probe(path)
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1",
         "-pix_fmt", "bgr24", "-f", "rawvideo", "-"], capture_output=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(
        int(info["height"]), int(info["width"]), 3).astype(int)


def test_the_clip_says_where_it_sits(films):
    x, y, w, h = films["crop_stats"]["crop"]
    assert inpaint.patch_crop(films["crop_clip"]) == [x, y, w, h, W, H]
    assert w * h < 0.5 * W * H and not (x % 2 or y % 2 or w % 2 or h % 2)
    assert films["whole_stats"]["crop"] is None
    assert inpaint.patch_crop(films["whole_clip"]) is None
    assert films["crop_stats"]["frames"] == films["whole_stats"]["frames"]


def test_a_cropped_twin_makes_the_same_film(films):
    x, y, w, h = films["crop_stats"]["crop"]
    whole, crop, none = (_frame(films[n], 1.0) for n in ("whole", "crop", "none"))
    k = whole.shape[1] / float(W)
    assert np.abs(whole - crop).mean() < 3.0
    box = [int(v * k) for v in (0.40 * W, 0.35 * H, 0.10 * W, 0.25 * H)]
    hole = np.s_[box[1]:box[1] + box[3], box[0]:box[0] + box[2]]
    assert np.abs(crop[hole] - none[hole]).mean() > 15       # repainted
    # No rectangle shows: just inside the clip's edge is the upload's picture.
    x, y, w, h = [int(v * k) for v in (x, y, w, h)]
    ring = np.zeros(whole.shape[:2], bool)
    ring[y + 2:y + h - 2, x + 2:x + w - 2] = True
    ring[y + 12:y + h - 12, x + 12:x + w - 12] = False
    assert np.abs(crop - none)[ring].mean() < 6.0
    # ...and the window's end hands back to the upload.
    assert np.abs(_frame(films["crop"], 1.8) - _frame(films["none"], 1.8)).mean() < 2.0


def test_most_of_the_frame_stays_whole():
    reg = inpaint._Region({"x": 0.02, "y": 0.02, "w": 0.96, "h": 0.96, "fill": "box"}, W, H)
    assert inpaint._crop_box([reg], W, H) == (0, 0, W, H)


def test_a_cropped_twin_has_its_own_key():
    fp = "a" * 40
    key = schemas.patch_clip_key(7, fp, 2, full=True, crop=True)
    assert key not in (schemas.patch_clip_key(7, fp, 2, full=True),
                       schemas.patch_clip_key(7, fp, 2))
    assert schemas.patch_clip_key(7, fp, 2, full=True) == f"patches/7/{fp[:16]}_r2_full.mp4"
