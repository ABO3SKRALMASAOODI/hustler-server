"""#2931 p6743 (11 Dec): find_activity on an 86-minute recording decoded the
whole file in one pass, ran out of its 420 s budget at 3000 s of source, threw
the 3000 s away, and did the same on the next call. A long source is measured
in windows, several at once, each kept as it finishes; a call measures the
windows its range needs and a later call resumes."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pytest  # noqa: E402

import activity  # noqa: E402
import agent_tools  # noqa: E402
from tests.test_p0_60_find_activity import RALLIES, DURATION, _match_clip  # noqa: E402


@pytest.fixture(scope="module")
def match(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("p2931") / "match.mp4")
    _match_clip(path)
    return path


class _Ctx:
    def __init__(self, proxy, workdir):
        self._proxy, self.workdir = proxy, workdir
        self.job, self.db, self.project_id = {}, None, None
        self.editing_metrics = {}
        self.index = {"video": {"duration": DURATION}}

    def proxy_path(self):
        return self._proxy


def _keep(out):
    return json.loads(out.split("KEEP LIST", 1)[1].split(": ", 1)[1].split("\n", 1)[0])


def test_windows_cover_the_range():
    assert activity.chunks_for(5185, 0, None) == list(range(9))
    assert activity.chunks_for(5185, 1250, 1900) == [2, 3]
    assert activity.chunks_for(5185, 5100, None) == [8]


def test_windowed_track_gives_the_one_pass_stretches(match, tmp_path, monkeypatch):
    whole = agent_tools.find_activity(type("C", (_Ctx,), {})(match, str(tmp_path)))
    monkeypatch.setattr(agent_tools, "_activity_source_duration", lambda ctx: DURATION)
    monkeypatch.setattr(activity, "CHUNK_S", 20.0)
    monkeypatch.setattr(agent_tools, "_proxy_key", lambda ctx: None)
    out = agent_tools.find_activity(_Ctx(match, str(tmp_path)))
    assert out.startswith("ACTIVITY") and "MEASURED SO FAR" not in out
    keep = _keep(out)
    for a, b in RALLIES:
        assert any(s <= a and e >= b for s, e in keep)
    assert abs(sum(b - a for a, b in keep) - sum(b - a for a, b in _keep(whole))) < 4.0


def test_a_range_late_in_the_file_measures_only_its_windows(match, tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "CHUNK_S", 20.0)
    monkeypatch.setattr(agent_tools, "_proxy_key", lambda ctx: None)
    asked = []
    real = activity.measure_chunks
    monkeypatch.setattr(activity, "measure_chunks",
                        lambda p, d, idx, *a, **k: asked.append(list(idx)) or real(p, d, idx, *a, **k))
    out = agent_tools.find_activity(_Ctx(match, str(tmp_path)), start=44, end=60)
    assert asked == [[2]]
    keep = _keep(out)
    assert any(s <= 47.0 and e >= 58.0 for s, e in keep)        # source seconds, not window seconds
    assert all(40.0 <= s and e <= 61.5 for s, e in keep)


def test_a_budget_cut_keeps_the_finished_windows_and_the_next_call_resumes(match, tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "CHUNK_S", 20.0)
    monkeypatch.setattr(agent_tools, "_proxy_key", lambda ctx: "proxies/p2931.mp4")
    monkeypatch.setattr(agent_tools.storage, "exists", lambda key: False)
    stored = []
    monkeypatch.setattr(agent_tools.storage, "upload_file", lambda path, key, ct=None: stored.append(key))
    agent_tools._ACTIVITY_CHUNKS.clear()
    agent_tools._ACTIVITY_TRACKS.clear()
    real = activity.measure_chunks
    measured = []

    def first_only(p, d, idx, *a, **k):          # the budget ends after one window
        measured.append(list(idx))
        return real(p, d, list(idx)[:1], *a, **k)
    monkeypatch.setattr(activity, "measure_chunks", first_only)
    out = agent_tools.find_activity(_Ctx(match, str(tmp_path)))
    assert "MEASURED SO FAR: 0-20s" in out and "call find_activity again" in out
    assert any(".c20.0.json" in k for k in stored)
    monkeypatch.setattr(activity, "measure_chunks", lambda p, d, idx, *a, **k: measured.append(list(idx)) or real(p, d, idx, *a, **k))
    out = agent_tools.find_activity(_Ctx(match, str(tmp_path)))
    assert measured[-1] == [1, 2, 3]               # window 0 is not decoded again
    assert "MEASURED SO FAR" not in out
    assert any(k.endswith(".json") and ".c20." not in k for k in stored)   # the whole track is kept
    agent_tools._ACTIVITY_CHUNKS.clear()
    agent_tools._ACTIVITY_TRACKS.clear()
