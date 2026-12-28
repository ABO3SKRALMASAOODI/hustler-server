"""q1221 cause 1 (#3380, p6882 and p6879): one beat-cut path for whatever the
timeline is made of.

- p6882: six sneaker clips = one kept span of the first upload + five spliced
  clips. beat_align_cuts slid only junctions BETWEEN kept spans and answered
  NO CHANGE three times while every visible cut was off the music's beat.
- p6879: "cut on the beat of my own song" with no track placed answered
  "REJECTED: there is no music in this edit" although the upload's own audio
  had 389 measured beats.
- plan_to_music refused a plan on every beat for 143 edits over a 60-edit
  limit; a tool's own write is applied in chunks, never refused for size.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_tools  # noqa: E402
from timeline import Timeline  # noqa: E402
from schemas import default_edl  # noqa: E402


class Ctx:
    def __init__(self, edl, duration=6.6, has_main=True):
        self.duration = duration
        self.has_main_video = has_main
        self.index = {"video": {"duration": duration}, "words": [], "sentences": []}
        self._edl = edl
        self._asset_perception = {}
        self.written = []
        self.db = None
        self.project_id = 1

    def latest_edl(self):
        return {"version": 1 + len(self.written), "json": self._edl}

    def write_edl(self, edl, desc):
        self._edl = edl
        self.written.append(desc)
        return f"EDL v{len(self.written)} -> v{len(self.written) + 1}: {desc}"

    def clamp(self, t):
        return max(0.0, min(float(t), self.duration))


CLIPS = [5.4, 7.6, 4.7, 15.9, 11.1]       # p6882's spliced clips, in order
FILE_LEN = 20.0                            # every clip file has room to grow


def _montage_edl():
    e = default_edl(6.6)
    e["keep"] = [[0.0, 6.5]]
    e["inserts"] = [{"id": f"c{k}", "kind": "video", "asset_key": f"clips/{k}.mp4",
                     "at_output_s": 6.5, "duration_s": d}
                    for k, d in enumerate(CLIPS)]
    total = 6.5 + sum(CLIPS)
    e["music"] = [{"id": "m1", "storage_key": "music/dark.mp3", "start": 0.0,
                   "end": total, "gain_db": -4.0, "duck": False, "loop": True}]
    return e


def _visible_cuts(edl):
    tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed") or [])
    ends = [tl.offsets[i] + tl.seg_out_len[i] for i in range(len(tl.segs))]
    ends += [st + d for st, d in tl.insert_positions()]
    return sorted(ends)[:-1], tl.out_duration


def test_p6882_insert_edges_land_on_the_beat(monkeypatch):
    monkeypatch.setattr(agent_tools, "_resolve_media_asset",
                        lambda ctx, key, kinds: ({"storage_key": key}, None))
    monkeypatch.setattr(agent_tools, "_asset_media_duration", lambda ctx, a: FILE_LEN)
    ctx = Ctx(_montage_edl())
    before, _ = _visible_cuts(ctx._edl)
    grid = 60.0 / 92.0                       # a 92 BPM song: no cut is on it yet
    assert any(abs(c / grid - round(c / grid)) * grid > 0.05 for c in before)
    res = agent_tools.beat_align_cuts(ctx, tolerance_s=0.35, bpm=92)
    assert res.startswith("EDL v"), res
    cuts, _ = _visible_cuts(ctx._edl)
    assert len(cuts) == 5
    frame = 1 / 30.0
    for c in cuts:
        assert abs(c / grid - round(c / grid)) * grid <= frame, (c, cuts)
    # every clip is still there, none swallowed
    assert [i["id"] for i in ctx._edl["inserts"]] == [f"c{k}" for k in range(5)]
    assert "spliced clip" in res and "Longest shot" in res


def test_a_clip_never_grows_past_its_file(monkeypatch):
    monkeypatch.setattr(agent_tools, "_resolve_media_asset",
                        lambda ctx, key, kinds: ({"storage_key": key}, None))
    # each file is exactly as long as its block: they may only get shorter
    lens = {f"clips/{k}.mp4": d for k, d in enumerate(CLIPS)}
    monkeypatch.setattr(agent_tools, "_asset_media_duration",
                        lambda ctx, a: lens[a["storage_key"]])
    ctx = Ctx(_montage_edl())
    res = agent_tools.beat_align_cuts(ctx, tolerance_s=0.5, bpm=92)
    assert res.startswith("EDL v"), res
    for it in ctx._edl["inserts"]:
        assert it["duration_s"] <= lens[it["asset_key"]] + 1e-6


def test_clip_only_program_is_aligned(monkeypatch):
    monkeypatch.setattr(agent_tools, "_resolve_media_asset",
                        lambda ctx, key, kinds: ({"storage_key": key}, None))
    monkeypatch.setattr(agent_tools, "_asset_media_duration", lambda ctx, a: FILE_LEN)
    e = _montage_edl()
    e["keep"] = []
    for it in e["inserts"]:
        it["at_output_s"] = 0.0
    ctx = Ctx(e, has_main=False)
    res = agent_tools.beat_align_cuts(ctx, every_s=0.5)
    assert res.startswith("EDL v"), res
    cuts, _ = _visible_cuts(ctx._edl)
    assert all(abs(c * 2 - round(c * 2)) / 2 <= 1 / 30.0 for c in cuts), cuts


def test_p6879_own_song_beats_when_no_track_is_placed(monkeypatch):
    e = default_edl(30.0)
    e["keep"] = [[0.0, 4.9], [6.27, 12.1], [13.0, 30.0]]
    e["music"] = []
    ctx = Ctx(e, duration=30.0)
    period = 60.0 / 173.5
    beats = [round(0.1 + k * period, 3) for k in range(int(29.8 / period))]
    monkeypatch.setattr(agent_tools, "_get_perception",
                        lambda c: {"v": 1, "bpm": 173.5, "bpm_conf": 0.8,
                                   "beats": beats, "vb_env": [], "vb_env_fps": 8.0})
    res = agent_tools.beat_align_cuts(ctx, source="music")
    assert res.startswith("EDL v"), res
    edges = [x for span in ctx._edl["keep"] for x in span][1:-1]
    assert all(min(abs(b - t) for b in beats) < 0.02 for t in edges), edges


def test_plan_to_music_applies_a_plan_over_sixty_edits(monkeypatch):
    import test_w2d_montage as W
    ctx = W.ctx_with(monkeypatch, W.pool(n=12, dur=30.0),
                     m=W.rmap(bpm=128.0, n=150, intro=0, drop_at=100),
                     keep=((0.0, 58.0),))
    ctx.edl["music"][0]["end"] = 58.0
    out = W.MT.plan_to_music(ctx, 0, 56)
    assert not out.startswith("REJECTED"), out[:300]
    assert out.startswith("EDL v"), out[:300]
