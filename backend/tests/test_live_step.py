"""Ticket #842: the Studio is told the step a turn is inside, and only that run's."""
from datetime import datetime, timezone

from video_services import live_step

ROW = {"state": "running", "total_claims": 1,
       "created_at": datetime(2026, 12, 22, 17, 17, 51, tzinfo=timezone.utc),
       "live_step": {"tool": "erase_region", "claim": 1,
                     "at": "2026-12-22T17:23:12.000Z"}}


def test_the_running_step_is_sent():
    assert live_step.for_job(ROW) == {
        "step": {"tool": "erase_region", "at": "2026-12-22T17:23:12.000Z"}}
    naive = dict(ROW, created_at=ROW["created_at"].replace(tzinfo=None))
    assert live_step.for_job(naive)


def test_another_runs_step_is_never_shown():
    assert live_step.for_job(dict(ROW, state="done")) == {}
    assert live_step.for_job(dict(ROW, state="queued")) == {}
    assert live_step.for_job(dict(ROW, total_claims=2)) == {}       # retried
    late = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)       # payload copied by a resume
    assert live_step.for_job(dict(ROW, created_at=late)) == {}


def test_rows_without_a_step_or_with_a_broken_one():
    for bad in (None, "x", {}, {"tool": "a"}, {"tool": "a", "claim": 1, "at": "soon"},
                {"claim": 1, "at": "2026-12-22T17:23:12.000Z"}):
        assert live_step.for_job(dict(ROW, live_step=bad)) == {}
