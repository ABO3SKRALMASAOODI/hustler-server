"""P0 #93 (22 Dec 2026, project 6907, job 146700): a repaint of a 120 fps
gameplay recording was ended at the flat 600 s lease, run again unchanged and
ended again: 22 minutes, nothing erased."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config      # noqa: E402
import remote      # noqa: E402

SLOWEST_S_PER_FRAME = 0.08      # the box's own ledger, 18-22 Dec 2026


def _job(work=None, parent="agent_turn"):
    return {"type": "clean", "payload": {"work": work, "parent": parent}}


@pytest.mark.parametrize("seconds,fps,mpx", [
    (434.0, 120.0, None), (600.0, 120.0, None), (434.0, 60.0, 2.0736),
    (120.0, 30.0, 2.0736)])
def test_a_repaints_lease_covers_every_window_the_tool_accepts(seconds, fps, mpx):
    lease = remote._call_lease_s(_job({"seconds": seconds, "fps": fps, "mpx": mpx}))
    size = max(1.0, (mpx or 0) / config.CLEAN_LEASE_FRAME_MPX)
    assert lease >= seconds * fps * size * SLOWEST_S_PER_FRAME
    assert lease <= config.cloudflare_timeout_for("agent_turn") - 600


def test_a_short_or_unknown_repaint_keeps_at_least_the_flat_lease():
    flat = config.cloudflare_timeout_for("clean")
    assert remote._call_lease_s({"type": "clean", "payload": {}}) == flat
    assert remote._call_lease_s(_job("bad")) == flat
    assert remote._call_lease_s(_job({"seconds": "x"})) == flat
    # No frame rate known: the most inpaint ever reads.
    assert config.clean_lease_s({"seconds": 100}) == \
        config.clean_lease_s({"seconds": 100, "fps": 120})


def test_a_repaint_inside_an_mcp_tool_never_outlives_it(monkeypatch):
    parent = config.cloudflare_timeout_for("mcp_tool")
    long = {"seconds": 434.0, "fps": 120.0}
    assert remote._call_lease_s(_job(long, "mcp_tool")) + 60 < parent
    calls = []

    def run(job):
        calls.append(job)
        raise RuntimeError("Box clean call exceeded its executor lease while stopping")
    monkeypatch.setattr(remote, "_run_remote", run)
    with pytest.raises(RuntimeError):
        remote.run_clean_remote(1, _job(long, "mcp_tool")["payload"])
    assert len(calls) == 1
    with pytest.raises(RuntimeError):
        remote.run_clean_remote(1, _job({"seconds": 1, "fps": 30}, "mcp_tool")["payload"])
    assert len(calls) == 3
