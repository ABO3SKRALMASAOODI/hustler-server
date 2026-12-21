"""q1221 cause 3 (#2165, p6883): a 566 s Hindi story read over ONE still image got
a 53 s first cut that held the still for 51 s, cut away twice for ~1 s (an LAPD
car in an Indian story) and laid no music. On a measured still the story's
pictures are planned for the whole film with the story's setting in every query,
the still moves between them and a bed is chosen for the mood."""
import json
import sys
import os

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import still_story  # noqa: E402


def _curve(change):
    n = len(change)
    return (np.arange(n) / 4.0, np.asarray(change, np.float32), np.zeros(n))


def test_a_still_is_measured_and_footage_is_not():
    rng = np.random.default_rng(1)
    still = np.abs(rng.normal(0, 0.2, 400))
    still[100] = 30.0                     # one dissolve to a second image
    moving = 3.0 + np.abs(rng.normal(0, 2, 400))
    assert still_story.is_still(_curve(still))
    assert not still_story.is_still(_curve(moving))
    assert not still_story.is_still(None)


def test_stretches_cover_every_hold_past_five_seconds():
    got = still_story.still_stretches(53.0, [(7.5, 8.5), (40.4, 41.4)], start=3.0)
    assert got == [(8.5, 40.4), (41.4, 53.0)]


def test_plan_keeps_pictures_inside_their_stretch_with_the_setting():
    stretches = [(3.0, 20.0), (25.0, 31.0)]
    answer = {"setting": "rural India, today", "mood": "slow dark suspense",
              "pictures": [{"stretch": 0, "at": 4.0, "query": "Indian police jeep at night"},
                           {"stretch": 0, "at": 4.5, "query": "too close to the first"},
                           {"stretch": 0, "at": 12.0, "query": "forest lake at dusk India"},
                           {"stretch": 1, "at": 30.5, "query": "campfire by a car"},
                           {"stretch": 7, "at": 2.0, "query": "no such stretch"}]}
    moments, setting = still_story.plan_pictures(stretches, answer, 53.0)
    assert setting == "rural India, today"
    assert [m["query"] for m in moments] == ["Indian police jeep at night",
                                             "forest lake at dusk India", "campfire by a car"]
    for m in moments:
        assert 2.0 <= m["duration_s"] <= 3.5
        k = 0 if m["at"] < 21 else 1
        assert stretches[k][0] <= m["at"] and m["at"] + m["duration_s"] <= stretches[k][1] + 1e-6


class _Ctx:
    def __init__(self, prog):
        self.prog = prog
        self.edl = {"keep": [[100.0, 100.0 + prog]], "fx": [], "effects": {"zooms": []}, "music": []}
        self.index = {"words": [{"w": f"w{k}", "t0": 100.0 + k * 0.5, "t1": 100.0 + k * 0.5 + 0.4}
                                for k in range(int(prog * 2) - 2)]}
        self.first_cut_model = "claude-haiku-5-5"

    def latest_edl(self):
        return {"json": self.edl}


def test_fill_leaves_no_hold_over_five_seconds_moves_the_still_and_lays_a_bed(monkeypatch):
    import first_cut_visual as fcv
    import music_choose
    prog = 53.0
    ctx = _Ctx(prog)
    ctx.edl["fx"] = [{"type": "broll", "start": 7.5, "end": 8.5}]

    def ask(ctx_, spend, lines, stretches):
        pics = []
        for n, (a, b) in enumerate(stretches):
            t = a + 0.5
            while t + 2.0 <= b:
                pics.append({"stretch": n, "at": t, "query": "Indian village at night"})
                t += 4.5
        return {"setting": "India", "mood": "dark suspense", "pictures": pics}

    calls = []

    def run(ctx_, steps, name, args, started):
        calls.append((name, args))
        if name == "source_broll":
            for m in args["moments"]:
                ctx_.edl["fx"].append({"type": "broll", "start": m["at"],
                                       "end": m["at"] + m["duration_s"]})
        return "EDL v2: ok"

    monkeypatch.setattr(still_story, "_ask", ask)
    monkeypatch.setattr(fcv, "verify_broll", lambda *a, **k: [])
    monkeypatch.setattr(fcv, "keyed_video_providers", lambda: None)
    import stock
    monkeypatch.setattr(stock, "video_available", lambda: True)
    placed = []
    monkeypatch.setattr(music_choose, "choose", lambda film, ctx=None: {"cid": "x", "film": film})
    monkeypatch.setattr(music_choose, "place",
                        lambda ctx_, choice: placed.append(choice) or "EDL v9: music")
    steps = []
    added = still_story.fill(ctx, steps, 0.0, run, {"usd": 0.0}, 3.0)
    cov = sorted((f["start"], f["end"]) for f in ctx.edl["fx"])
    holds, t = [], 3.0
    for a, b in cov + [(prog, prog)]:
        holds.append(a - t)
        t = max(t, b)
    assert max(holds) <= still_story.STILL_MAX_S + 1e-6, holds
    zooms = [a for n, a in calls if n == "add_zoom"]
    assert zooms and all(z["end"] - z["start"] >= still_story.ZOOM_MIN_S for z in zooms)
    assert placed and "dark suspense" in placed[0]["film"]["brief"]
    assert any("music bed" in x for x in added)
