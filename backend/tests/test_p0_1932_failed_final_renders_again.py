"""Ticket #1932 (11 Dec 2026): a failed final never closes its version.

Pro customer p6604's v84 final failed on 8 Dec with an ffmpeg exit our
worker labelled ``deterministic_ffmpeg`` (sub-frame slivers on rotated 4K
Android footage). That fault was fixed and live on 9 Dec, but
``_request_final`` kept answering 409 ``edit_required`` to every Download of
v84 because a "deterministic" failure row existed, so the customer stayed
stuck with a fixed renderer. Download now renders the version again; an
invalid timeline is still caught by the preflight before any render.
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest                      # noqa: E402
from flask import Flask            # noqa: E402

from routes import video           # noqa: E402

FAILED_144133 = {
    "id": 144133,
    "error": "ffmpeg failed (exit 234): Input #1, mov,mp4 ... rotation of 90.00",
    "result": {"failure": {"kind": "deterministic_ffmpeg",
                           "retryable": False}},
}


class _Cur:
    """Answers like production for p6604 v84: no final asset, nothing
    running, and the failed job 144133 for the same version."""

    def __init__(self, failed):
        self.failed, self.row, self.sql = failed, None, []

    def execute(self, sql, params=()):
        self.sql.append(sql)
        self.row = None
        if "SELECT version, json FROM edls" in sql:
            self.row = {"version": 84, "json": {}}
        elif "state = 'failed'" in sql:
            self.row = self.failed

    def fetchone(self):
        return self.row


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setattr(video, "_project_for_user",
                        lambda cur, pid, uid: {"id": pid})
    monkeypatch.setattr(video, "_obsolete_failed_render_version",
                        lambda *a: None)
    monkeypatch.setattr(video, "_active_original",
                        lambda *a: {"duration_s": 158, "meta": {}})
    monkeypatch.setattr(video, "_export_edl_error", lambda *a: None)
    events, queued = [], []
    monkeypatch.setattr(video, "record_client_event",
                        lambda *a, **k: events.append(a[2]))
    monkeypatch.setattr(video, "_enqueue",
                        lambda *a, **k: queued.append(a) or 145001)
    return events, queued


def _request(cur):
    with Flask(__name__).app_context():
        got = video._request_final(cur, 3702, 6604, 84)
        resp, status = got if isinstance(got, tuple) else (got, 200)
        return resp.get_json(), status


@pytest.mark.parametrize("kind", ["deterministic_ffmpeg", "invalid_edl",
                                  "deterministic_input",
                                  "render_budget_exceeded"])
def test_download_after_a_failed_final_renders_again(wired, kind):
    events, queued = wired
    failed = {**FAILED_144133,
              "result": {"failure": {"kind": kind, "retryable": False}}}
    data, status = _request(_Cur(failed))
    assert status == 200 and data == {"job_id": 145001}
    assert queued and queued[0][3] == "final"
    assert "export_blocked" not in events
    assert "export_job_started" in events


def test_an_invalid_timeline_is_still_caught_before_rendering(monkeypatch,
                                                              wired):
    events, queued = wired
    monkeypatch.setattr(video, "_export_edl_error",
                        lambda *a: "clip 3 ends before it starts")
    data, status = _request(_Cur(FAILED_144133))
    assert status == 409 and data["code"] == "edit_required"
    assert not queued
