"""EDIT-CORE wave 4, round 3 (lane C): refusals on the editing path become repairs, and the reply's
measured facts come from the render and this request's EDL diff (RATING-R2, 18 Dec 2026).

Each test replays the shape of a gate session's call on a fake context; none calls a model."""

import copy
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agent_tools                                         # noqa: E402
import schemas                                             # noqa: E402
from tools_ext import punctuation_tools as P               # noqa: E402


class _DB:
    def run(self, fn, *a):
        return {}


class Ctx:
    def __init__(self, edl, shots=None, words=None, duration=98.0):
        self.db, self.project_id, self.duration = _DB(), 1, duration
        self.index = {"words": words or [], "video": {"fps": 25.0, "duration": duration},
                      "shots": shots or []}
        self.has_main_video = True
        self._asset_perception = {}
        self.version = 3
        self.edl = schemas.validate_edl(copy.deepcopy(edl), duration).model_dump()
        self.written = []

    def latest_edl(self):
        return {"version": self.version, "json": copy.deepcopy(self.edl)}

    def write_edl(self, edl, desc):
        self.edl = edl
        self.written.append(desc)
        self.version += 1
        return f"EDL v{self.version - 1} -> v{self.version}: {desc}"

    def clamp(self, t):
        return max(0.0, min(float(t), self.duration))

    def proxy_path(self):
        raise RuntimeError("no proxy in tests")


@pytest.fixture(autouse=True)
def _no_perception(monkeypatch):
    def nope(ctx):
        raise RuntimeError("no audio analysis in tests")
    monkeypatch.setattr(agent_tools, "_get_perception", nope)


def _junctions(ctx):
    return [(j["at"], j["style"]) for j in ctx.edl.get("fx") or [] if j["type"] == "junction"]


# ── 1. set_transitions on joins inside one shot (p5725 request 3, p5728 request 2) ──

ONE_SHOT = [{"id": 0, "start": 0.0, "end": 98.0}]
# Idle stretches cut out of one continuous take: every join is inside the shot.
IDLE_CUT = {"keep": [[0.0, 35.0], [38.0, 52.25], [55.0, 70.0]]}


def test_a_dissolve_on_a_join_inside_one_shot_is_applied_not_refused():
    ctx = Ctx(IDLE_CUT, shots=ONE_SHOT)
    # p5725: the editor named the stretch around the 35 s join; the old code answered
    # "REJECTED: no scene change in this program" twice and the join stayed a jump cut.
    out = agent_tools.set_transitions(ctx, "dissolve", 0.6, start=34.7, end=35.3)
    assert out.startswith("EDL"), out
    assert _junctions(ctx) == [(35.0, "fade_black")]
    assert "inside one shot" in out


def test_every_join_inside_one_shot_gets_the_transition_the_editor_asked_for():
    ctx = Ctx(IDLE_CUT, shots=ONE_SHOT)
    # p5728: set_transitions(dissolve, scope=scene) on a film cut from one wide shot
    out = agent_tools.set_transitions(ctx, "dissolve", 0.25, scope="scene")
    assert out.startswith("EDL"), out
    assert _junctions(ctx) == [(35.0, "fade_black"), (49.25, "fade_black")]
    ctx2 = Ctx(IDLE_CUT, shots=ONE_SHOT)
    out = agent_tools.set_transitions(ctx2, "whip_left", 0.2, scope="scene", max_transitions=3)
    assert out.startswith("EDL"), out
    assert ctx2.edl["effects"]["transition"]["style"] == "whip_left"
    assert ctx2.edl["effects"]["transition"]["scope"] == "every_cut"


def test_set_junction_at_named_joins_inside_one_shot_places_them():
    ctx = Ctx(IDLE_CUT, shots=ONE_SHOT)
    out = P.set_junction(ctx, "dissolve", at=[35.0, 49.25], duration=0.6)
    assert out.startswith("EDL"), out
    assert _junctions(ctx) == [(35.0, "fade_black"), (49.25, "fade_black")]


# ── 2. shape_music on a track with no bar grid (p5725 request 2) ──

def _slowed_track():
    """A slowed song as the rhythm engine reads it: kicks and snares, no confident downbeats, no
    structural drop."""
    onsets = [{"t": round(0.5 + 0.9 * k, 3), "cls": "kick" if k % 2 == 0 else "snare",
               "strength": 0.9 if k in (11, 20) else 0.5} for k in range(40)]
    return {"version": 1, "source": "music", "clock": "media", "ref": {}, "producer": "test@1",
            "bpm": 66.0, "beats": [round(0.5 + 0.9 * k, 3) for k in range(40)], "downbeats": [],
            "onsets": onsets, "sections": [], "drops": [], "gaps": [], "confidence": 0.2,
            "downbeat_confidence": 0.1, "duration": 37.0}


def test_shape_music_lands_a_track_with_no_bar_grid(monkeypatch):
    sys.path.insert(0, HERE)
    import w2_support as S
    from tools_ext import montage_tools as MT
    keys = {"music/t.mp3": {"storage_key": "music/t.mp3", "duration_s": 37}}
    ctx = S.Ctx(S.edl(music=[{"id": "m1", "storage_key": "music/t.mp3", "start": 0.0,
                              "end": 20.0, "provenance": "user_upload"}]), keys=keys)
    monkeypatch.setitem(MT._MAPS, "music/t.mp3", _slowed_track())
    out = MT.shape_music(ctx, payoff=9.4)
    # the old code: "REJECTED: no confident bar grid in this track ..."
    assert out.startswith("EDL v"), out
    assert "no confident bar grid" in out and "lands on the payoff at 9.40s" in out
    fitted = ctx.edl["music"][0]
    assert fitted["offset_s"] is not None and fitted["offset_s"] >= 0.0
    # with nothing named it says what the track offers instead of refusing
    probe = MT.shape_music(ctx, dry_run=True)
    assert probe.startswith("NO CHANGE") and "landings sound at" in probe


# ── 3. add_accent on the cuts of a talk whose cutaways are overlays (p5711 request 2) ──

def _cutaway(oid, start, dur):
    return {"id": oid, "kind": "image", "asset_key": f"media/p1/{oid}.jpg", "start": start,
            "duration_s": dur, "fit": "cover", "x": 0.5, "y": 0.5, "scale": 1.0}


def test_accents_on_cut_land_on_the_cutaways_of_one_kept_talk():
    edl = {"keep": [[0.0, 46.58]],
           "overlays": [_cutaway("ov1", 5.0, 3.0), _cutaway("ov2", 20.0, 4.0)]}
    ctx = Ctx(edl, duration=46.58)
    # the editor's call, end a hair past the programme
    out = P.add_accent(ctx, "white_hit", on="cut", start=0, end=46.6, density="sparse",
                       intensity=0.6)
    assert out.startswith("EDL"), out          # old code: REJECTED (end past the programme)
    starts = sorted(i["start"] for i in ctx.edl["fx"] if i["type"] == "accent")
    assert starts and set(starts) <= {5.0, 8.0, 20.0, 24.0}
    ctx2 = Ctx(edl, duration=46.58)
    out = P.add_accent(ctx2, "white_hit", on="cut", count=4, density="sparse")
    assert out.startswith("EDL"), out          # old code: REJECTED "no cut moment"
    assert sorted(i["start"] for i in ctx2.edl["fx"] if i["type"] == "accent") == [
        5.0, 8.0, 20.0, 24.0]


# ── 4. add_finish past its range (p5873 request 2) ──

def test_a_finish_asked_past_its_strength_is_laid_at_its_strongest():
    from tools_ext import finish_tools as F
    ctx = Ctx({"keep": [[0.0, 35.27]]}, duration=35.27)
    out = F.add_finish(ctx, "film", start=0.0, end=35.27, strength=1.5, stage="pre_captions")
    assert out.startswith("EDL"), out          # old code: REJECTED (strength <= 1)
    item = next(i for i in ctx.edl["fx"] if i["type"] == "finish")
    assert item["strength"] == 1.0 and "strength 1.5" in out
    out = F.add_finish(ctx, "film", scale=40, palette="iron")
    assert out.startswith("EDL"), out
    item = [i for i in ctx.edl["fx"] if i["type"] == "finish"][-1]
    assert item["scale"] == 10.0 and not item.get("palette")


# ── 5. the reply's facts: the measured frame and only what this request added (p5717, p5591) ──

def test_the_reply_facts_carry_the_measured_frame_and_a_covered_move():
    import edit_scope
    from types import SimpleNamespace as NS
    before = {"keep": [[0.0, 92.88]], "effects": {"zooms": []}, "overlays": []}
    after = {"keep": [[0.0, 92.88]],
             "effects": {"zooms": [{"id": "zm1", "start": 90.88, "end": 92.88, "mode": "push_in",
                                    "strength": 0.08}]},
             "overlays": [{"id": "ov1", "kind": "image", "fit": "cover", "scale": 1.0,
                           "start": 90.62, "duration_s": 2.25,
                           "asset_key": "generated/1/freeze-fa12bad9254a.png"}]}
    ctx = NS(turn_start_edl={"json": before},
             latest_edl=lambda: {"version": 28, "json": after},
             last_preview={"edl_version": 28, "width": 1280, "height": 720, "duration_s": 92.88})
    edit_scope.disclose(ctx, "The full video is now a vertical 9:16 edit with a slow push-in.")
    told = ctx.retained_reply_facts["description"]
    assert "The rendered film is 1280x720, landscape 16:9." in told
    assert "camera move zm1 at 90.9-92.9 s" in told and "under the full-frame picture ov1" in told
    assert "a still frame of the film itself" in told


def test_the_reply_facts_say_the_uploads_own_pictures_are_not_new():
    import edit_scope
    from types import SimpleNamespace as NS
    photo = {"id": "ov1", "kind": "image", "fit": "cover", "scale": 0.4, "start": 0.0,
             "duration_s": 3.0, "asset_key": "uploads/1/man-in-suit.jpg"}
    broll = {"id": "br1", "type": "broll", "stage": "screen", "start": 15.56, "end": 17.96,
             "fit": "cover", "moment": "Show Oscar Piastri in McLaren where it is named",
             "credit": {"title": "Piastri 2025 Espagne Grand Prix"}}
    before = {"keep": [[0.0, 22.5]], "overlays": [photo], "fx": []}
    after = {"keep": [[0.0, 22.5]], "overlays": [photo], "fx": [broll]}
    ctx = NS(turn_start_edl={"json": before}, latest_edl=lambda: {"version": 22, "json": after},
             last_preview={"edl_version": 22, "width": 1080, "height": 1920})
    edit_scope.disclose(ctx, "The film now shows a young man in a McLaren racing suit.")
    told = ctx.retained_reply_facts["description"]
    assert "vertical 9:16" in told
    assert "picture over the film br1 at 15.6-18.0 s (Piastri 2025 Espagne Grand Prix" in told
    assert "ov1" not in told.split("Added by this request:")[1].split("Every other")[0]
    assert "was there before this request" in told


# ── 6. re-cut to the track (p5737 request 2: fireworks to LUZ ROJA (Slowed)) ──

def _slowed_hits_track(dur=40.0):
    """A synthetic slowed track: a low thump every ~0.93 s with a little swing, analysed by the
    real rhythm engine. Returns (rhythm map, the true hit times)."""
    import numpy as np
    import rhythm
    from rhythm import dsp
    sr = dsp.SR
    y = np.zeros(int(sr * dur), dtype=np.float32)
    hits = [round(0.6 + 0.93 * k + (0.05 if k % 3 == 0 else 0.0), 3)
            for k in range(int((dur - 1.0) / 0.93))]
    n_len = int(0.25 * sr)
    tt = np.arange(n_len) / sr
    for t in hits:
        n = int(t * sr)
        burst = 0.9 * np.sin(2 * np.pi * 55 * tt) * np.exp(-tt * 18) + \
            0.3 * np.random.RandomState(n).randn(n_len) * np.exp(-tt * 60)
        y[n:n + n_len] += burst.astype(np.float32)
    return dict(rhythm.analyze_samples(y), duration=dur), hits


def test_beat_align_cuts_recuts_touching_source_shots_onto_the_tracks_hits(monkeypatch):
    from tools_ext import montage_tools
    from timeline import Timeline
    rmap, hits = _slowed_hits_track()
    monkeypatch.setattr(montage_tools, "_track_map", lambda c, item: rmap)
    # the upload's own shots, exposed as touching keep spans (p5737's edl-18 shape)
    cuts = [7.76, 9.18, 13.13, 15.25, 17.65, 21.91, 26.41, 30.35, 34.63]
    shots = [{"id": k, "start": a, "end": b}
             for k, (a, b) in enumerate(zip([0.0] + cuts, cuts + [38.0]))]
    keep = [[s["start"], s["end"]] for s in shots]
    music = [{"id": "mus1", "storage_key": "fetched/1/luz.mp3", "start": 0.0, "end": 38.0,
              "provenance": "user_named"}]
    ctx = Ctx({"keep": keep, "music": music}, shots=shots, duration=38.0)
    out = agent_tools.beat_align_cuts(ctx, tolerance_s=0.1, source="music", bpm=112.4)
    # old code: "NO CHANGE: no cut moved — ... had no beat within 0.1s (or the move would collide
    # with the next span)"
    assert out.startswith("EDL v"), out
    assert "Re-cut to the track" in out
    new_keep = ctx.edl["keep"]
    tl = Timeline(new_keep, [], [])
    # the order of the footage is kept and each source shot is still there
    assert [k[0] for k in new_keep] == sorted(k[0] for k in new_keep)
    assert [round(k[0], 2) for k in new_keep] == [0.0] + cuts
    # every change of shot now sounds on a hit of the track (within a frame and a half)
    landed = [tl.offsets[i] + tl.seg_out_len[i] for i in range(len(new_keep) - 1)]
    assert all(min(abs(p - h) for h in hits) <= 0.06 for p in landed), landed
    # the film shortens only by the trims, under a hit spacing per cut
    assert tl.out_duration >= 38.0 - 0.93 * len(cuts)


def test_recut_to_grid_keeps_order_and_skips_trims_into_words():
    grid = [2.0, 5.0, 8.0]
    keep = [[0.0, 2.3], [3.0, 6.4], [7.0, 10.0]]       # cuts at 2.3, then 5.4 once 2.3 moves
    words = [{"w": "hello", "t0": 5.5, "t1": 6.2}]       # the 5.0 trim would end at 6.0, mid-word
    new, rep = agent_tools.recut_to_grid(keep, grid, (), words)
    assert new[0] == [0.0, 2.0] and rep["moved"] == 1 and rep["in_word"] == 1
    assert new[1] == [3.0, 6.4] and new[2] == [7.0, 10.0]


def test_plan_to_music_cuts_a_track_with_no_beat_grid_on_its_hits(monkeypatch):
    sys.path.insert(0, HERE)
    import w2_support as S
    from tools_ext import montage_tools as MT
    rows = [{"storage_key": f"clips/c{k}.mp4", "kind": "video_clip", "duration_s": 12.0}
            for k in range(9)]
    keys = {r["storage_key"]: r for r in rows}
    keys["music/t.mp3"] = {"storage_key": "music/t.mp3", "duration_s": 37}
    ctx = S.Ctx(S.edl(music=[{"id": "m1", "storage_key": "music/t.mp3", "start": 0.0,
                              "end": 20.0, "provenance": "user_upload"}]), keys=keys)
    monkeypatch.setattr(MT, "_project_assets", lambda c, kinds: rows)
    monkeypatch.setattr(MT, "_library", lambda c, keys: {})
    track = dict(_slowed_track(), beats=[])            # no steady beat grid at all
    monkeypatch.setitem(MT._MAPS, "music/t.mp3", track)
    out = MT.plan_to_music(ctx, start=0.0, end=18.0, on="beat", dry_run=True)
    # old code: "REJECTED: no confident beat grid in the user's track (rubato or beatless)"
    assert out.startswith("DRY RUN"), out
    assert "on its hits" in out
