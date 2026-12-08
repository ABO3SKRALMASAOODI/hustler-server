"""#2685 (p6658, a payer): the end card rendered near-white where the reply
said cream, a title sat on the collar; with no ask ledger reply_truth only
rewrote the reply and the turn ended with the misses. The contradicted
claims now go back to the editor as work, once per film state."""
import agent_loop
import llm
import reply_truth


class _Ctx:
    ask_verdict = None

    def __init__(self):
        self.last_preview = {"edl_version": 19, "storage_key": "p/19.mp4"}

    def latest_edl(self):
        return {"version": 19, "json": {}}


def _rows(monkeypatch, rows):
    monkeypatch.setattr(llm, "helper_lane", lambda ctx, c: (c, "m"))
    monkeypatch.setattr(reply_truth, "check", lambda *a, **k: rows)
    monkeypatch.setattr(agent_loop.quality_verifier, "request_text_for",
                        lambda ctx: "cream #F3EDE0 end card")


def test_a_contradicted_claim_is_work_once_per_film(monkeypatch):
    _rows(monkeypatch, [{"quote": "the cream card", "status": "contradicted",
                         "seen": "near-white, not cream"},
                        {"quote": "logo removed", "status": "supported"}])
    ctx = _Ctx()
    note = agent_loop._truth_repair(ctx, object(), "m", "the cream card ...")
    assert note and "near-white" in note and "fix each one on the film" in note
    assert "logo removed" not in note
    # the same film again: the editor's honest reply stands
    assert agent_loop._truth_repair(ctx, object(), "m", "x") is None
    # a new render of a new version is checked again
    ctx.last_preview = {"edl_version": 20, "storage_key": "p/20.mp4"}
    ctx.latest_edl = lambda: {"version": 20, "json": {}}
    assert agent_loop._truth_repair(ctx, object(), "m", "x")


def test_no_time_or_nothing_contradicted_settles(monkeypatch):
    _rows(monkeypatch, [{"quote": "q", "status": "supported"}])
    assert agent_loop._truth_repair(_Ctx(), object(), "m", "d") is None
    assert agent_loop._truth_repair(_Ctx(), object(), "m", "d",
                                    allow=False) is None
