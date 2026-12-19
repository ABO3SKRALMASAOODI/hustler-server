"""#3244 (p6853, 17 Dec): a phone clip of two hands, mean luma 25 in the
upload, came out of the first cut at 27: the look could move exposure a
quarter stop at most. An upload whose bright tenth is dim is lifted to light
(black held) before the look is solved; a lit upload solves as before."""
import numpy as np

from score import grade


def _frames(lo, hi, seed=0):
    rng = np.random.default_rng(seed)
    v = rng.uniform(lo, hi, (6, 40, 64))
    rgb = np.stack([v, v * 0.95, v * 1.05], axis=-1)
    return np.clip(rgb, 0, 255).astype(np.uint8)


def _mean_luma(arr, look):
    # the light alone (the shadow hue is the look's design, measured apart)
    px = grade.pixels(arr)
    out, _ = grade.apply(px, {"base": look.get("base") or {}})
    y = 0.2126 * out[:, 0] + 0.7152 * out[:, 1] + 0.0722 * out[:, 2]
    return float(y.mean() * 255.0), float(np.percentile(y, 1) * 255.0)


def test_a_dark_upload_is_lifted_to_light_with_black_held():
    arr = _frames(2, 55)                        # mean ~ 25, like p6853
    before = float(grade.pixels(arr).mean() * 255.0)
    look = grade.solve(arr, "cream_teal", "S9")
    assert look["lift"] >= 1.0, look
    mean, p1 = _mean_luma(arr, look)
    assert mean >= before * 1.8, (before, mean)
    p1_before = float(np.percentile(grade.pixels(arr).mean(axis=1), 1) * 255)
    assert p1 <= p1_before + 3.0, (p1_before, p1)
    black, _ = grade.apply(np.zeros((1, 3)), {"base": look["base"]})
    assert float(black.max()) * 255.0 <= 1.0
    assert "lifted" in grade.line(look)


def test_a_lit_upload_takes_no_lift():
    arr = _frames(20, 235, seed=3)
    look = grade.solve(arr, "cream_teal", "S9")
    assert look["lift"] == 0.0
    assert abs((look.get("base") or {}).get("ev", 0.0)) <= grade.EV_MAX + 1e-9


def test_a_low_key_film_with_highlights_is_left_to_the_look():
    rng = np.random.default_rng(5)
    v = np.where(rng.random((6, 40, 64)) < 0.9, rng.uniform(2, 40, (6, 40, 64)),
                 rng.uniform(180, 250, (6, 40, 64)))
    arr = np.clip(np.stack([v, v, v], axis=-1), 0, 255).astype(np.uint8)
    look = grade.solve(arr, "night", "P5")
    assert look["lift"] == 0.0


def test_the_chain_lifts_an_upload_in_the_dark(monkeypatch):
    # the chain's film (the Director fell back) had no light at all
    import time
    from types import SimpleNamespace
    import first_cut
    calls = []
    monkeypatch.setattr(first_cut, "_upload_frames", lambda ctx: _frames(2, 55))
    monkeypatch.setattr(first_cut, "_run",
                        lambda ctx, steps, name, args, started: calls.append((name, args)) or "EDL v2")
    ctx = SimpleNamespace(latest_edl=lambda: {"json": {"effects": {}}})
    applied = []
    first_cut._lift_dark_upload(ctx, [], time.monotonic(), applied)
    (name, args), = calls
    assert name == "set_grade_custom" and args["gain"] == 1.0
    assert 1.0 <= args["gain"] + args.get("exposure", 0.0) <= grade.LIFT_MAX
    assert applied and "lifted" in applied[0]
    # a lit upload is left in its own light
    calls.clear()
    monkeypatch.setattr(first_cut, "_upload_frames", lambda ctx: _frames(20, 235, seed=3))
    first_cut._lift_dark_upload(ctx, [], time.monotonic(), [])
    assert calls == []
