"""#2357 (p6543): a 708 s screen recording with 8 spoken words was one speech
'gap' read as a single block (all live or all dead), so 'cut only the waits'
kept all 708 s or cut whole pages. The still stretches inside it are read."""
import numpy as np

import liveness


def _track():
    fps = 4.0
    m = np.full(int(60 * fps), 0.002, np.float32)      # a still screen
    for a, b in ((5, 9), (20, 22), (40, 48)):          # page loads, scrolls
        m[int(a * fps):int(b * fps)] = 0.3
    return {"fps": fps, "t0": 0.0, "motion": m.tolist(), "level": None}


def test_the_waits_inside_a_long_live_gap_are_found():
    parts = liveness.still_parts(_track(), 0.0, 60.0, 1.0)
    assert [(round(a), round(b)) for a, b in parts] == [(0, 5), (9, 20), (22, 40), (48, 60)]
    # every change of the picture stays outside the parts
    for a, b in parts:
        for ca, cb in ((5, 9), (20, 22), (40, 48)):
            assert b <= ca or a >= cb


def test_annotate_attaches_the_still_parts_to_a_long_live_gap():
    gaps = [{"start": 0.0, "end": 60.0}]
    liveness.annotate(gaps, _track(), shots=[5.0, 20.0, 40.0])
    assert len(gaps[0]["still_parts"]) == 4      # read part by part, live or not


def test_a_sounding_still_picture_is_not_a_wait():
    t = _track()
    t["level"] = [-20.0] * len(t["motion"])            # a song over a held slide
    assert liveness.still_parts(t, 0.0, 60.0, 1.0) == []


def test_cut_silences_cuts_the_waits_of_a_screen_recording_and_keeps_every_change(monkeypatch):
    from copy import deepcopy
    import agent_tools
    tr = dict(_track(), duration=60.0, version=2, audio=None)

    class Ctx:
        duration = 60.0
        index = {"video": {"duration": 60.0, "fps": 25}, "silences": [],
                 "shots": [{"start": 0.0}, {"start": 5.0}, {"start": 20.0}, {"start": 40.0}],
                 "words": [{"w": "مرحبا", "t0": 0.1, "t1": 0.6}]}
        workdir = "."
        edl = {"keep": [[0.0, 60.0]]}

        def latest_edl(self):
            return {"version": 1, "json": deepcopy(self.edl)}

        def write_edl(self, edl, description):
            self.edl = deepcopy(edl)
            return "EDL v2 " + description
    monkeypatch.setattr(agent_tools, "_liveness_track", lambda c, lo, hi, measure=True: (tr, None))
    ctx = Ctx()
    out = agent_tools.cut_silences(ctx, min_silence_s=1.0, padding_s=0.12)
    assert out.startswith("EDL v"), out
    keep = ctx.edl["keep"]
    for a, b in ((5, 9), (20, 22), (40, 48)):          # every change kept
        assert any(x <= a + 0.01 and b - 0.01 <= y for x, y in keep), (a, b, keep)
    kept = sum(y - x for x, y in keep)
    assert kept < 30.0 and "wait(s)" in out
