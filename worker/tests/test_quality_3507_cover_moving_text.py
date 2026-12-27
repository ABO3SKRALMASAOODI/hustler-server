"""#3507 (p6907, 26 Dec 2026): covering a moving name ended on fixed boxes; the name stayed readable
in at least 24 of 42 sampled frames while a bar covered an empty corner. blur_region(text=...) now
finds the text, follows it, covers it only while it shows, checks and repairs."""
import shutil
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

import text_cover

W, H, FPS, DUR = 960, 540, 10, 12.0
NAME = "AHMET YILMAZ"


def _pos(t):
    """Where the name is at second t: it moves right for 0-5 s, is gone 5-8 s, back 8-12 s."""
    if 5.0 <= t < 8.0:
        return None
    if t < 5.0:
        return (int(60 + 70 * t), int(120 + 20 * t))
    return (500, 400)


def _video(path):
    rng = np.random.default_rng(3)
    base = (rng.random((H, W, 3)) * 60 + 40).astype(np.uint8)
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H))
    for i in range(int(DUR * FPS)):
        t = i / FPS
        img = base.copy()
        cv2.rectangle(img, (0, 0), (W, 30), (20, 20, 20), -1)
        p = _pos(t)
        if p:
            cv2.putText(img, NAME, p, cv2.FONT_HERSHEY_DUPLEX, 1.1, (255, 255, 255), 2, cv2.LINE_AA)
        out.write(img)
    out.release()


def _true_box(t):
    p = _pos(t)
    if not p:
        return None
    (tw, th), base = cv2.getTextSize(NAME, cv2.FONT_HERSHEY_DUPLEX, 1.1, 2)
    return [p[0] / W, (p[1] - th) / H, (p[0] + tw) / W, (p[1] + base) / H]


@pytest.fixture
def clip(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    path = tmp_path / "src.mp4"
    _video(path)
    return str(path)


def test_the_follower_finds_the_moving_text_and_nothing_where_it_is_gone(clip):
    img = text_cover._frame(clip, 1.0, W, H)
    seeds = {0: _true_box(1.0)}
    tpl = text_cover._templates([img], seeds, text_cover.FOLLOW_W / float(W))
    hits = text_cover.follow(clip, W, H, 0.0, DUR, tpl)
    for k in range(int(DUR * text_cover.FOLLOW_FPS)):
        t = k / text_cover.FOLLOW_FPS
        truth = _true_box(t)
        if truth is None:
            assert k not in hits, t
        elif 0.3 < t < 4.7 or t > 8.3:
            assert k in hits, t
            box = hits[k][1]
            assert abs(box[0] - truth[0]) < 0.03 and abs(box[1] - truth[1]) < 0.04, (t, box, truth)


class _Tl:
    out_duration = DUR

    def out_to_src(self, t):
        return t if 0 <= t <= DUR else None


def test_one_call_covers_the_name_only_while_it_shows_and_follows_it(clip, tmp_path, monkeypatch):
    import agent_tools
    monkeypatch.setattr(agent_tools, "_original_local", lambda ctx: clip)
    monkeypatch.setattr(text_cover, "_program", lambda ctx, edl: _Tl())
    asked = []

    def ask(ctx, system, text, sheets, name):
        asked.append(name)
        if name == "check_text_cover":
            return {}
        times = [t for t, _s in text_cover.sample_times(_Tl(), 0.0, DUR, text_cover.SEED_FRAMES)]
        return {i: _true_box(t) for i, t in enumerate(times) if _true_box(t)}
    monkeypatch.setattr(text_cover, "_ask", ask)
    ctx = NS(workdir=str(tmp_path / "wd"), latest_edl=lambda: {"json": {"keep": [[0, DUR]], "fx": []}})
    items, report = text_cover.cover(ctx, NAME, "blur")
    assert asked == ["locate_named_text", "check_text_cover"]
    assert len(items) == 2, report
    first, second = items
    assert first["start"] < 0.5 and 4.6 < first["end"] < 5.4
    assert 7.6 < second["start"] < 8.4 and second["end"] >= 11.5
    assert first["stage"] == "world" and first["effect"] == "blur"
    keys = first["region"]["keys"]
    assert len(keys) >= 6
    # the cover moves with the name
    assert keys[-1]["points"][0][0] - keys[0]["points"][0][0] > 0.25
    for k in keys:
        t = first["start"] + k["t"]
        truth = _true_box(t)
        (x0, y0), (x1, y1) = k["points"]
        assert x0 <= truth[0] + 0.01 and x1 >= truth[2] - 0.01 and y0 <= truth[1] + 0.01 and y1 >= truth[3] - 0.01


def test_a_cover_still_readable_on_the_check_is_drawn_again_larger(clip, tmp_path, monkeypatch):
    import agent_tools
    monkeypatch.setattr(agent_tools, "_original_local", lambda ctx: clip)
    monkeypatch.setattr(text_cover, "_program", lambda ctx, edl: _Tl())

    def ask(ctx, system, text, sheets, name):
        if name == "check_text_cover":
            return {0: [0.1, 0.1, 0.2, 0.2]}
        times = [t for t, _s in text_cover.sample_times(_Tl(), 0.0, DUR, text_cover.SEED_FRAMES)]
        return {i: _true_box(t) for i, t in enumerate(times) if _true_box(t)}
    monkeypatch.setattr(text_cover, "_ask", ask)
    ctx = NS(workdir=str(tmp_path / "wd"), latest_edl=lambda: {"json": {"keep": [[0, DUR]], "fx": []}})
    items, report = text_cover.cover(ctx, NAME, "black")
    assert any("still readable" in r and "1.7x" in r for r in report)
    k0 = items[0]["region"]["keys"][0]["points"]
    k1 = items[1]["region"]["keys"][0]["points"]
    assert (k0[1][1] - k0[0][1]) > (k1[1][1] - k1[0][1])
    assert items[0]["effect"] == "tint" and items[0]["colour"] == "#000000"


def test_the_items_validate_as_region_effects():
    from fx_schemas.composite import RegionFx
    run_a = [(t / 2.0, t / 2.0, [0.1 + t / 40.0, 0.2, 0.3 + t / 40.0, 0.25]) for t in range(8)]
    run_b = [(9.0, 9.0, [0.5, 0.7, 0.7, 0.75])]
    for mode in ("blur", "pixelate", "black"):
        for item in text_cover.region_items([run_a, run_b], mode, ["txc1", "txc2"]):
            RegionFx.model_validate(item)
