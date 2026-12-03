"""p6511 (#2278): justify_verification_findings was refused twice with
"PREREQUISITE: no complete verification record exists for EDL v39" because
the agent had made a small grade change after the render that read the
finding; each refusal cost a full 96 s render just to file the judgement."""

import inspect
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agent_tools                                            # noqa: E402

FID = "vf_f41329619ad45336"


class _DB:
    def __init__(self):
        self.saved = {}

    def run(self, fn, *a):
        if fn.__name__ == "upsert_verification_record":
            self.saved[a[1]] = a[2]
            return True
        return None


class Ctx:
    def __init__(self):
        self.db, self.project_id = _DB(), 6511
        finding = {"finding_id": FID, "code": "repeated_phrase",
                   "department": "audio", "message": "REPEATED WORDS ..."}
        self.verification_records = {38: {
            "project_id": 6511, "edl_version": 38, "findings": [finding],
            "unresolved_findings": [finding], "justifications": []}}
        self.last_taste = []

    def latest_edl(self):
        return {"version": 39, "json": {"keep": [[0.0, 96.41]]}}


def test_justified_on_the_record_that_holds_it_and_carried():
    ctx = Ctx()
    out = agent_tools.justify_verification_findings(
        ctx, [FID], "The phrase is the actor's performed line, one take, "
        "heard as one continuous delivery in the v38 preview.")
    assert "PREREQUISITE" not in out and "carried to v39" in out, out
    assert ctx.db.saved[38]["unresolved_findings"] == []
    assert [r["finding_id"] for r in ctx.carried_justifications] == [FID]


def test_the_next_record_is_built_with_the_carried_judgement():
    src = inspect.getsource(agent_tools)
    assert 'justified=list(getattr(ctx, "carried_justifications", None)' in src


def test_nothing_to_justify_is_still_named():
    ctx = Ctx()
    ctx.verification_records = {}
    out = agent_tools.justify_verification_findings(
        ctx, [FID], "The phrase is the actor's performed line, one take.")
    assert out.startswith("PREREQUISITE")
