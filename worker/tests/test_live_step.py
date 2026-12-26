"""Ticket #842: the step an editor turn is inside is named while it runs.

Job 146700 (p6907) spent 1,379 s in one erase_region call. A step row is
written when the tool returns, so the Studio showed the step before it."""
import contextlib
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_loop                                             # noqa: E402
import db as dbx                                              # noqa: E402


class HDB:
    def __init__(self, fail=False):
        self.wrote, self.fail, self.resets = [], fail, 0

    def run(self, fn, *args):
        assert fn is dbx.write_live_step
        if self.fail:
            raise RuntimeError("connection lost")
        self.wrote.append(args)

    def reset(self):
        self.resets += 1


@contextlib.contextmanager
def clock(monkeypatch, start=1000.0):
    t = [start]
    monkeypatch.setattr(dbx.time, "monotonic", lambda: t[0])
    try:
        yield t
    finally:
        dbx.LIVE_STEPS.clear()


def test_a_long_step_is_written_once_with_how_long_it_has_run(monkeypatch):
    with clock(monkeypatch) as t:
        h = HDB()
        dbx.live_step_start(7, "erase_region")
        t[0] += 3
        dbx._write_live_steps(h, [7])
        assert h.wrote == []                      # a short step costs nothing
        t[0] += 20
        dbx._write_live_steps(h, [7])
        dbx._write_live_steps(h, [7])
        assert h.wrote == [(7, "erase_region", 23.0)]
        dbx.live_step_end(7)
        dbx.live_step_start(7, "render_preview")
        t[0] += 20
        dbx._write_live_steps(h, [7])
        assert h.wrote[-1] == (7, "render_preview", 20.0)


def test_a_failed_write_is_retried_and_never_reaches_the_heartbeat(monkeypatch):
    with clock(monkeypatch) as t:
        dbx.live_step_start(7, "cut_silences")
        t[0] += 30
        bad = HDB(fail=True)
        dbx._write_live_steps(bad, [7])
        assert bad.resets == 1
        good = HDB()
        dbx._write_live_steps(good, [7])
        assert len(good.wrote) == 1


def test_a_finished_job_or_step_leaves_nothing_behind(monkeypatch):
    with clock(monkeypatch) as t:
        dbx.track_job(7)
        dbx.live_step_start(7, "look_at")
        dbx.untrack_job(7)
        t[0] += 60
        h = HDB()
        dbx._write_live_steps(h, [7])
        assert h.wrote == [] and dbx.LIVE_STEPS == {}
        dbx.live_step_end(7)                      # twice is fine
        dbx.live_step_start(None, "look_at")      # a turn without a job row
        assert dbx.LIVE_STEPS == {}


def test_the_heartbeat_and_the_editor_loop_both_carry_the_step():
    assert "_write_live_steps(hdb, ids)" in inspect.getsource(dbx.heartbeat_forever)
    src = inspect.getsource(agent_loop)
    start = src.index('dbx.live_step_start(job["id"], name)')
    body = src[start:start + 260]
    assert body.index("agent_tools.execute(ctx, name, args)") \
        < body.index("finally:") < body.index('dbx.live_step_end(job["id"])')
