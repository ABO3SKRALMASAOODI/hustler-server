"""#1903 p6744 (11 Dec): the First cut's 9:16 crop followed the action into
the upload's own black side bars (x 0.18, 3.7-10 s). The side bars are
measured (static_bands on the columns) and every follow key stays inside."""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import numpy as np  # noqa: E402

import first_cut  # noqa: E402


def _pillarboxed(n=12, h=54, w=96, bar=12, seed=3):
    rng = np.random.default_rng(seed)
    f = np.zeros((n, h, w), np.uint8)
    f[:, :, bar:w - bar] = rng.integers(30, 220, size=(n, h, w - 2 * bar))
    return list(f)


def test_side_bars_are_measured(monkeypatch):
    monkeypatch.setattr(first_cut, "_band_frames", lambda ctx: _pillarboxed())
    cols = first_cut.picture_columns(SimpleNamespace())
    assert cols and abs(cols[0] - 12 / 96) < 0.02 and abs(cols[1] - 84 / 96) < 0.02


def test_no_bars_no_change(monkeypatch):
    rng = np.random.default_rng(1)
    monkeypatch.setattr(first_cut, "_band_frames",
                        lambda ctx: list(rng.integers(30, 220, size=(12, 54, 96)).astype(np.uint8)))
    assert first_cut.picture_columns(SimpleNamespace()) is None


def test_follow_keys_stay_inside_the_picture():
    ww = (9 / 16) / (16 / 9)                       # a 9:16 crop of a 16:9 source
    spans = [{"t0": 3.0, "t1": 11.0, "k": [[3.47, 0.181, 0.5], [10.17, 0.181, 0.5], [11.0, 0.5, 0.5]]}]
    out, moved = first_cut.clamp_follow_to_columns(spans, [0.125, 0.875], ww)
    assert moved == 2
    for _t, x, _y in out[0]["k"]:
        assert x - ww / 2 >= 0.125 - 1e-6 and x + ww / 2 <= 0.875 + 1e-6
    assert out[0]["k"][2][1] == 0.5 and out[0]["t0"] == 3.0
    assert first_cut.clamp_follow_to_columns(spans, None, ww) == (spans, 0)
