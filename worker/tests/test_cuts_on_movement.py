"""p6766 (#2978): "cut spot on to the movement" only re-ran the music beat alignment; the leg movements were never
located. beat_align_cuts(source='motion') lands the cuts on the measured peaks of the picture's movement."""
import math

import activity
import agent_tools
from schemas import default_edl


def _track(peaks_at, dur=30.0, fps=10.0):
    n = int(dur * fps)
    motion = [0.02 + sum(math.exp(-((i / fps - p) ** 2) / 0.01) for p in peaks_at) for i in range(n)]
    return {"fps": fps, "motion": motion, "t0": 0.0, "duration": dur, "version": activity.ACTIVITY_VERSION}


def test_peaks_are_the_movement_hits():
    got = activity.peaks(_track([3.0, 7.4, 12.1, 20.0]))
    assert [round(t, 1) for t in got] == [3.0, 7.4, 12.1, 20.0]


class Ctx:
    def __init__(self, edl):
        self.duration = 30.0
        self.has_main_video = True
        self.index = {"video": {"duration": 30.0}, "words": [], "sentences": []}
        self._edl = edl
        self.written = []
        self.versions_written = []
        self.db = None
        self.project_id = 1

    def latest_edl(self):
        return {"version": 1 + len(self.written), "json": self._edl}

    def write_edl(self, edl, desc):
        self._edl = edl
        self.written.append(desc)
        return f"EDL v1 -> v2: {desc}"

    def clamp(self, t):
        return max(0.0, min(float(t), self.duration))


def test_cuts_move_onto_the_movement_peaks_even_with_music(monkeypatch):
    edl = default_edl(30.0)
    edl["keep"] = [[0.0, 7.2], [9.0, 12.3], [14.0, 30.0]]
    edl["music"] = [{"id": "m1", "storage_key": "music/1/song.mp3", "start": 0.0, "end": 25.0}]
    monkeypatch.setattr(agent_tools, "_activity_track", lambda ctx, **kw: (_track([7.4, 12.1, 20.0]), None))
    ctx = Ctx(edl)
    res = agent_tools.beat_align_cuts(ctx, source="motion")
    assert res.startswith("EDL v"), res
    keep = ctx._edl["keep"]
    assert keep[0][1] == 7.4 and keep[1][1] == 12.1
    assert "movement peaks" in res
