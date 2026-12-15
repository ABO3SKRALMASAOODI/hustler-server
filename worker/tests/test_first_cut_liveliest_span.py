"""p6841 #3164: a long low-speech take with no shorter plan keeps its liveliest 45 s, not its opening (15 Dec)."""
from types import SimpleNamespace

import numpy as np

import first_cut


def _curves(duration=348.0, onset=57.0, fps=4.0):
    t = np.arange(int(duration * fps), dtype=np.float32) / fps
    rng = np.random.default_rng(1)
    diff = 0.5 + 0.1 * rng.random(t.size)
    diff[t >= onset] += 4.0 + rng.random(int((t >= onset).sum()))       # sticks and arms move
    db = -55 + rng.random(t.size)
    db[t >= onset] = -18 + 3 * rng.random(int((t >= onset).sum()))       # the kit plays
    return (t, diff.astype(np.float32), np.full(t.size, 80, np.float32)), (t, db.astype(np.float32))


def test_span_opens_on_the_performance_not_the_setup(monkeypatch):
    curve, sound = _curves()
    monkeypatch.setattr(first_cut, "_sound_curve", lambda ctx, fps=4.0: sound)
    a, b = first_cut.liveliest_span(SimpleNamespace(), curve, 0.0, 348.0, 45.0)
    assert 53.5 <= a <= 57.5, a
    assert abs((b - a) - 45.0) < 0.01


def test_sound_alone_still_finds_it(monkeypatch):
    curve, sound = _curves()
    monkeypatch.setattr(first_cut, "_sound_curve", lambda ctx, fps=4.0: sound)
    a, _b = first_cut.liveliest_span(SimpleNamespace(), None, 0.0, 348.0, 45.0)
    assert 53.5 <= a <= 57.5, a


def test_nothing_measured_keeps_the_opening(monkeypatch):
    monkeypatch.setattr(first_cut, "_sound_curve", lambda ctx, fps=4.0: None)
    assert first_cut.liveliest_span(SimpleNamespace(), None, 0.0, 348.0, 45.0) == [0.0, 45.0]
    assert first_cut.liveliest_span(SimpleNamespace(), None, 10.0, 40.0, 45.0) == [10.0, 40.0]
