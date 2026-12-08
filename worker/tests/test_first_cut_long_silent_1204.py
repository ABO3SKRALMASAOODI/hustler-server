"""P0 #76 (p6579, 4 Dec 2026): a long speechless upload with people in it.

A 24-min shooting-range video (1 transcribed word, people in most frames)
skipped the montage because of the face share meant for SHORT silent clips,
fell into the short-silent branch and kept all 1464 s as the first cut. Its
approval render never finished in the turn and the customer got "I couldn't
finish an automatic first cut". A long silent source is always cut short.
"""
import time

import agent_tools
import config
import continuous_cut
import first_cut

LONG = 1464.083


class _Ctx:
    def __init__(self, duration=LONG, q1=False):
        self.index = {"video": {"duration": duration, "width": 1080,
                                "height": 1920},
                      "words": [{"w": "go", "s": 3.0, "e": 3.2}],
                      "sentences": []}
        self.duration = duration
        self.first_cut_q1 = q1
        self.versions_written = []
        self.web_recordings = []
        self.last_preview = None
        self.keep = [[0.0, duration]]

    def latest_edl(self):
        return {"version": len(self.versions_written) + 1,
                "json": {"keep": self.keep, "frame": {"ratio": "source"}}}


def _chain(monkeypatch, ctx, curve=True, windows=((10.0, 13.0), (300.0, 303.5))):
    calls = []

    def execute(c, name, args):
        calls.append((name, args))
        if name == "keep_segments":
            c.keep = [list(map(float, s)) for s in args["segments"]]
        c.versions_written.append(len(c.versions_written) + 2)
        return f"EDL v{len(c.versions_written) + 1} ok"
    monkeypatch.setattr(agent_tools, "execute", execute)
    monkeypatch.setattr(first_cut, "_faces",
                        lambda index: {"share": 0.9, "bottom": 0.6, "width": 0.3})
    monkeypatch.setattr(first_cut, "_screen_like", lambda index: False)
    monkeypatch.setattr(first_cut, "_music_piece", lambda *a, **k: False)
    monkeypatch.setattr(first_cut, "_motion_curve",
                        lambda c: ([0.0, 1.0], [0.1, 0.9], [0.5, 0.5]) if curve else None)
    monkeypatch.setattr(first_cut, "montage_windows",
                        lambda cv, shots, d, **k: [list(w) for w in windows])
    monkeypatch.setattr(first_cut, "montage_scout",
                        lambda c, w, s, **k: (w, "On the *range*"))
    monkeypatch.setattr(continuous_cut, "plan_or_whole",
                        lambda c, spend: continuous_cut.whole_take(c))
    first_cut.video_chain(ctx, None, time.monotonic(), {"usd": 0.0})
    return calls


def _kept(ctx):
    return sum(b - a for a, b in ctx.keep)


def test_a_long_silent_upload_with_people_is_cut_to_its_moments(monkeypatch):
    ctx = _Ctx()
    calls = _chain(monkeypatch, ctx)
    assert any(n == "keep_segments" for n, _a in calls)
    assert _kept(ctx) <= config.FIRST_CUT_SHORT_SOURCE_S
    assert ctx.keep == [[10.0, 13.0], [300.0, 303.5]]


def test_no_motion_and_a_plan_that_keeps_it_all_still_ends_short(monkeypatch):
    ctx = _Ctx()
    _chain(monkeypatch, ctx, curve=False)
    assert 0 < _kept(ctx) <= 45.0 + 1e-6


def test_a_short_silent_clip_of_a_person_still_keeps_its_take(monkeypatch):
    ctx = _Ctx(duration=40.0)
    calls = _chain(monkeypatch, ctx)
    assert not any(n == "keep_segments" for n, _a in calls)
    assert ctx.keep == [[0.0, 40.0]]
