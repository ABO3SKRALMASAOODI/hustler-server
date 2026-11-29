"""An OOM-killed render runs once more on the 12 GiB batch lane (job 111131)."""
import types
import main
import remote
import failure_policy


def test_lane_honours_force_lane_only_for_valid_failover():
    job = {"type": "preview", "payload": {"force_lane": "batch"}}
    assert remote._cloudflare_lane_for(job) == "batch"
    assert remote._cloudflare_lane_for({"type": "preview", "payload": {}}) == "interactive"
    # an agent turn has no failover lane: a stray force_lane is ignored
    assert remote._cloudflare_lane_for({"type": "agent_turn", "payload": {"force_lane": "batch"}}) == "agent"


def _decision(kind):
    return types.SimpleNamespace(kind=kind, retryable=False, max_attempts=0,
                                 agent_repairable=False)


class FakeDb:
    def __init__(self):
        self.calls = []

    def run(self, fn, *args):
        self.calls.append((fn.__name__, args))
        return True


def test_oom_preview_escalates_once():
    db = FakeDb()
    job = {"id": 7, "type": "preview", "payload": {}}
    assert main._escalate_oom_render(db, job, RuntimeError("oom"), _decision("executor_memory"), 3)
    assert db.calls[0][0] == "escalate_render_lane" and db.calls[0][1][-1] == "batch"
    # already escalated: the ordinary policy decides
    job2 = {"id": 8, "type": "preview", "payload": {"force_lane": "batch"}}
    assert not main._escalate_oom_render(FakeDb(), job2, RuntimeError("oom"), _decision("executor_memory"), 3)


def test_other_failures_and_types_are_not_escalated():
    assert not main._escalate_oom_render(FakeDb(), {"id": 1, "type": "preview", "payload": {}},
                                         RuntimeError("x"), _decision("invalid_edl"), 1)
    assert not main._escalate_oom_render(FakeDb(), {"id": 1, "type": "agent_turn", "payload": {}},
                                         RuntimeError("x"), _decision("executor_memory"), 1)


# --- #438 / #2093 (30 Nov 2026): the orphan guardian escalates too ---------
# Job 140821 (p6406, 29 Nov) was OOM-killed on a 5 GiB box slot and settled
# by reconcile_remote_execution, which failed it outright: the agent then
# stripped 24 overlays and 6 sounds from the customer's edit to make it fit.

import db as dbx


OOM_ENVELOPE = {
    "error": ("ffmpeg was killed by the out-of-memory killer (exit -9; 1 "
              "kernel OOM kill(s) during the encode): this render's filter "
              "graph needs more memory than the executor has."),
    "retryable": False,
    "failure": {"kind": "executor_memory", "retryable": False,
                "max_attempts": 0, "agent_repairable": True},
    "timings": {},
}


class GuardianDb:
    def __init__(self):
        self.calls = []

    def run(self, fn, *args):
        self.calls.append(fn)
        if fn is dbx.get_job:
            return {"state": "running"}
        return True


def _row(payload, job_type="preview"):
    return {"provider": "box", "call_id": "bx-preview-p6406-35fc504c3b0873c9cba9",
            "function_name": "interactive", "job_id": 140821,
            "total_claims": 1, "type": job_type, "project_id": 6406,
            "user_id": 3555, "attempts": 1, "payload": payload}


def _settled_oom(monkeypatch):
    monkeypatch.setattr(remote, "_cloudflare_status", lambda *_a, **_k: {
        "status": "failed", "envelope": dict(OOM_ENVELOPE)})
    monkeypatch.setattr(remote, "check_executor_version", lambda quiet=True: "")


def test_guardian_escalates_an_oom_preview_to_the_batch_lane(monkeypatch):
    _settled_oom(monkeypatch)
    db = GuardianDb()
    event = remote.reconcile_remote_execution(
        db, _row({"execution_provider": "box"}))
    assert event["status"] == "requeued"
    assert dbx.escalate_render_lane in db.calls
    assert dbx.finish_job not in db.calls


def test_guardian_fails_an_oom_preview_already_on_the_batch_lane(monkeypatch):
    _settled_oom(monkeypatch)
    db = GuardianDb()
    event = remote.reconcile_remote_execution(
        db, _row({"execution_provider": "box", "force_lane": "batch"}))
    assert event["status"] == "failed"
    assert dbx.escalate_render_lane not in db.calls
    assert dbx.finish_job in db.calls


def test_main_and_guardian_share_one_rule():
    assert main.OOM_ESCALATE_TYPES is remote.OOM_ESCALATE_TYPES
