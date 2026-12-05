"""#2331 (p6535): gameplay asked INTO designed 'CLIP PENDIENTE' cards; add_overlay
with fit='cover' and scale 0.4 drew full-frame three times. A box is now
measurable from the picture and an overlay fills it."""
import numpy as np

import agent_tools
import placeholder_rect


def _trailer_frame(card=True):
    rng = np.random.default_rng(1)
    f = rng.integers(0, 255, (360, 640, 3)).astype(np.uint8)   # busy design
    if card:
        f[90:270, 200:520] = (30, 30, 34)                       # the flat card
        f[170:185, 300:420] = (240, 240, 240)                    # its printed label
    return f


def test_the_flat_card_is_measured_with_its_span():
    frames = {round(t * 4) / 4: _trailer_frame(1.0 <= t <= 3.5)
              for t in np.arange(0, 6, 0.25)}
    got = placeholder_rect.card_at(lambda t: frames.get(round(t * 4) / 4), 2.0, 6.0)
    x0, y0, x1, y1 = got["box"]
    assert abs(x0 - 200 / 640) < 0.02 and abs(x1 - 520 / 640) < 0.02
    assert abs(y0 - 90 / 360) < 0.02 and abs(y1 - 270 / 360) < 0.02
    assert got["start"] == 1.0 and 3.5 <= got["end"] <= 3.75


def test_no_card_on_a_busy_frame():
    assert placeholder_rect.find_cards(_trailer_frame(False)) == []


def test_cover_crop_gives_the_clip_the_boxs_shape():
    l, t, r, b = placeholder_rect.cover_crop(16 / 9, 1.0)
    assert t == 0 and b == 1 and abs((r - l) * 16 / 9 - 1.0) < 1e-3


class _Ctx:
    duration = 30.0
    workdir = "/tmp"
    index = {"video": {"width": 1920, "height": 1080}}

    def __init__(self):
        self.writes = []
        self._edl = {"keep": [[0.0, 30.0]], "overlays": [], "frame": {}}

    def latest_edl(self):
        return {"version": 3, "json": dict(self._edl)}

    def write_edl(self, edl, what):
        self.writes.append((edl, what))
        return f"EDL v3 -> v4: {what}"


def _stub(monkeypatch):
    asset = {"id": 5, "kind": "video_clip", "storage_key": "clips/1/g.mp4",
             "width": 1920, "height": 1080, "meta": {"filename": "g.mp4"}}
    monkeypatch.setattr(agent_tools, "_resolve_media_asset",
                        lambda c, k, kinds: (asset, None))
    monkeypatch.setattr(agent_tools, "_asset_media_duration", lambda c, a: 20.0)
    monkeypatch.setattr(agent_tools, "program_duration", lambda e: 30.0)
    import motion_tools
    monkeypatch.setattr(motion_tools, "_canvas_size", lambda c, e: (1920, 1080))


def test_overlay_fills_a_given_box(monkeypatch):
    _stub(monkeypatch)
    ctx = _Ctx()
    out = agent_tools.add_overlay(ctx, "clips/1/g.mp4", 4.0, duration_s=2.0,
                                  rect=[0.3, 0.25, 0.8, 0.75], fit="cover")
    assert out.startswith("EDL v"), out
    ov = ctx.writes[-1][0]["overlays"][-1]
    assert ov["fit"] is None and abs(ov["scale"] - 0.5) < 1e-6
    assert (ov["x"], ov["y"]) == (0.55, 0.5)
    assert ov["source_crop"] is not None and "fills the box" in out


def test_cover_with_its_own_scale_keeps_the_scale(monkeypatch):
    _stub(monkeypatch)
    ctx = _Ctx()
    out = agent_tools.add_overlay(ctx, "clips/1/g.mp4", 4.0, duration_s=2.0,
                                  fit="cover", scale=0.4, x=0.3, y=0.6)
    ov = ctx.writes[-1][0]["overlays"][-1]
    assert ov["fit"] is None and ov["scale"] == 0.4 and "FULL-FRAME" not in out


def test_placeholder_rect_reads_the_card(monkeypatch):
    _stub(monkeypatch)
    monkeypatch.setattr(agent_tools, "_program_rgb",
                        lambda c, e, t: _trailer_frame(1.0 <= t <= 3.5))
    ctx = _Ctx()
    out = agent_tools.add_overlay(ctx, "clips/1/g.mp4", 1.0, rect="placeholder@2")
    assert out.startswith("EDL v"), out
    ov = ctx.writes[-1][0]["overlays"][-1]
    assert abs(ov["scale"] - 0.5) < 0.03 and "placeholder card measured" in out
    assert 2.4 <= ov["duration_s"] <= 2.8
