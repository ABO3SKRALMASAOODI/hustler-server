"""Ticket #3203: a subscriber's staged clips are analysed as they land."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import analysis_ahead  # noqa: E402


class Cur:
    def __init__(self, others=True, routing=None, switch=None, broken=False):
        self.kv = {"box_routing": routing if routing is not None else
                   {"enabled": True, "stages": {"paying": True}},
                   "analysis_ahead": switch}
        self.others, self.broken = others, broken
        self.sql, self.one = [], None

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.sql.append(s)
        if "FROM app_kv" in s:
            if self.broken:
                raise RuntimeError("db hiccup")
            value = self.kv.get(params[0])
            self.one = {"value": value} if value is not None else None
        elif "FROM assets" in s:
            self.one = {"x": 1} if self.others else None

    def fetchone(self):
        return self.one


def _run(cur, gated=False):
    queued = []

    def enqueue(c, project_id, user_id, jtype, payload):
        queued.append((project_id, user_id, jtype, payload))
        return 71
    job = analysis_ahead.maybe_enqueue(cur, 3, 7, 41, gated, enqueue)
    return job, queued


def test_a_staged_clip_gets_one_hidden_job():
    job, queued = _run(Cur())
    assert job == 71
    assert queued == [(7, 3, "index", {
        "asset_id": 41, "ahead": True, "proxy_only": True,
        "execution_provider": "box"})]


@pytest.mark.parametrize("cur,gated", [
    (Cur(), True),                              # the subscribe wall
    (Cur(others=False), False),                 # becomes the main video
    (Cur(routing={"enabled": False}), False),   # not on the fixed-cost box
    (Cur(switch={"on": False}), False),         # the kill switch
])
def test_not_queued(cur, gated):
    assert _run(cur, gated) == (None, [])


def test_a_problem_here_never_loses_the_upload():
    cur = Cur(broken=True)
    assert _run(cur) == (None, [])
    assert "ROLLBACK TO SAVEPOINT analysis_ahead" in cur.sql


def test_readers_that_wait_for_an_analysis_leave_ahead_jobs_out():
    root = os.path.join(os.path.dirname(__file__), "..")
    for path in ("ops_loop/gaps.py", "video_services/held_request.py",
                 "upload_proxy.py"):
        text = open(os.path.join(root, path)).read()
        assert "payload->>'ahead', '') <> 'true'" in text, path
