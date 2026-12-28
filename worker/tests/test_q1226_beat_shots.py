"""q1226 cause 3 (#2553, #3647): "cut it to the beat" with the customer's own song (p6939).

A finished 20 s animation is one kept span, so the beat tools answered NO CHANGE: the shot changes inside an
upload were not cuts they could move. The uploaded song (99.97 BPM, confidence 0.85) was never placed; the
editor cut to the film's own weak 55 BPM pulse (0.41) and 98% of the picture stayed the upload.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_tools  # noqa: E402
from schemas import default_edl  # noqa: E402
from test_q1221_beat_cuts_any_timeline import Ctx, _visible_cuts  # noqa: E402

SHOTS = [0.0, 3.33, 7.12, 11.27, 15.61]
PERIOD = 60.0 / 99.97
SONG = {"id": 7, "storage_key": "music/6939/song.mp3", "filename": "song.mp3", "duration_s": 30.0,
        "created_at": "2026-12-25"}


def _ctx():
    e = default_edl(20.0)
    e["keep"] = [[0.0, 20.0]]
    e.pop("music", None)
    ctx = Ctx(e, duration=20.0)
    ctx.index["shots"] = [{"start": t} for t in SHOTS]
    ctx._asset_perception[SONG["storage_key"]] = {
        "bpm": 99.97, "bpm_conf": 0.85, "energy_bin_s": 0.5, "energy": [-10.0] * 60,
        "beats": [round(0.1 + k * PERIOD, 3) for k in range(int(29.0 / PERIOD))]}
    return ctx


def _place(ctx, key, start=None, end=None, purpose=None, **kw):
    edl = dict(ctx.latest_edl()["json"])
    edl["music"] = [{"id": "m1", "storage_key": key, "start": 0.0, "end": 20.0, "gain_db": -4.0,
                     "duck": False, "loop": True}]
    return ctx.write_edl(edl, "placed the song")


def test_the_uploaded_song_is_placed_and_the_shot_changes_land_on_its_beat(monkeypatch):
    monkeypatch.setattr(agent_tools, "_uploaded_song", lambda ctx: SONG)
    monkeypatch.setattr(agent_tools, "add_music", _place)
    monkeypatch.setattr(agent_tools, "_get_perception", lambda ctx: {"bpm": 55.0, "bpm_conf": 0.41,
                                                                     "beats": [k * 60 / 55.0 for k in range(20)]})
    ctx = _ctx()
    res = agent_tools.beat_align_cuts(ctx)
    assert res.startswith("EDL v"), res
    music = ctx._edl.get("music") or []
    assert music and music[0]["storage_key"] == SONG["storage_key"]          # the customer's song is in the mix
    assert "99.97 BPM measured from the music" in res and "shot changes" in res
    beats = ctx._asset_perception[SONG["storage_key"]]["beats"]
    cuts, _ = _visible_cuts(ctx._edl)
    on = [c for c in cuts if min(abs(c - b) for b in beats) <= 2 / 30.0]
    assert len(cuts) == 4 and len(on) >= 3                                    # most changes within 2 frames
    assert len(ctx.written) == 2                                              # one call: place + cut


def test_the_footage_grid_also_moves_the_uploads_own_shot_changes(monkeypatch):
    """p6879: with no song at all, the upload's own beat re-times its shot changes."""
    monkeypatch.setattr(agent_tools, "_uploaded_song", lambda ctx: None)
    grid = [round(0.05 + k * 0.5, 3) for k in range(40)]
    monkeypatch.setattr(agent_tools, "_get_perception", lambda ctx: {"bpm": 120.0, "bpm_conf": 0.8, "beats": grid})
    ctx = _ctx()
    res = agent_tools.beat_align_cuts(ctx, source="video")
    assert res.startswith("EDL v"), res
    keep = ctx._edl["keep"]
    ends = [b for _a, b in keep[:-1]]
    assert len(keep) >= 4 and all(min(abs(e - g) for g in grid) < 0.02 for e in ends)
