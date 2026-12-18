"""#3192 (p6845): seconds 6-9 of a stock clip, never looked at, were placed as a cutaway; hair covers
the lens there and the film went near-black. The placed window is measured on its own frames and slides
to the nearest clean stretch of the same clip."""
import cv2
import numpy as np

import window_check


def _frames(tmp_path, dark):
    def fn(ctx, asset, times, width, tag):
        out = []
        rng = np.random.default_rng(0)
        for i, t in enumerate(times):
            if any(a <= t <= b for a, b in dark):
                im = np.full((180, 320), 8, np.uint8)
            else:
                im = rng.integers(40, 220, (180, 320)).astype(np.uint8)
            p = str(tmp_path / f"f{i}.jpg")
            cv2.imwrite(p, im)
            out.append((i, p))
        return out, None
    return fn


def test_a_dark_window_slides_to_the_nearest_clean_stretch(tmp_path):
    start, note = window_check.place(None, {}, 6.0, 3.0, 30.0, _frames(tmp_path, [(7.8, 9.6)]))
    assert start != 6.0 and not (start < 9.6 and start + 3.0 > 7.8)
    assert abs(start - 6.0) <= 4.0 and "nearest clean stretch" in note


def test_a_clean_window_stands(tmp_path):
    start, note = window_check.place(None, {}, 2.0, 3.0, 30.0, _frames(tmp_path, [(20.0, 22.0)]))
    assert start == 2.0 and note == ""


def test_no_frames_leaves_the_window_as_asked():
    start, note = window_check.place(None, {}, 6.0, 3.0, 30.0, lambda *a: ([], "no executor"))
    assert start == 6.0 and note == ""


def test_a_second_placement_of_one_clip_is_named():
    edl = {"overlays": [{"asset_key": "fetched/6845/stock/2857199d.mp4", "start": 31.0}]}
    assert "already plays at 31 s" in window_check.repeat_note(edl, "2857199d.mp4", 2.0, 3.0)
    assert window_check.repeat_note(edl, "f3c780e0.mp4", 2.0, 3.0) == ""
