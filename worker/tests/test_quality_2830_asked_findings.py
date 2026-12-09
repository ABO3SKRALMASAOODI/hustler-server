"""#2830 (p6697) and #2278 (p6694, p6693, paying): the editor's own render
checks called the asked effects defects (the glow's fog, the flash's white
joins, the chromatic split) and the performed repeat a cut to make; the
editor removed them, re-added others and looped to the no-progress stop. A
model reads each blocking finding against the ask ledger: a finding that is
the ask's own signature is an advisory the editor keeps."""
import json
from types import SimpleNamespace

import agent_tools
import quality_verifier as qv
import request_scope
import schemas
from score import asks

LEDGER = {"asks": [
    {"id": "a1", "kind": "edit", "said": "add effects on the main cuts",
     "want": "glow, flash and chromatic effects land on the main cuts"},
    {"id": "a2", "kind": "keep", "said": "keep the line I repeat, it is performed",
     "want": "the repeated line stays"}], "leave": []}

FOG = "picture QC: FOGGED PICTURE 12.0-12.6s: the glow washes the frame"
JOIN = "picture QC: WHITE JOIN at 18.2s: two white frames at the cut"
FACE = "picture QC: TEXT ON A FACE at 30.0s: 'tx2' covers the speaker"
REPEAT = 'Repeated words: "say it again, say it again" at 40.1s - cut it'


def _edl():
    return schemas.validate_edl(schemas.default_edl(60.0), 60.0).model_dump()


def _kw(findings):
    return dict(preview={"edl_version": 3, "storage_key": "k",
                         "duration_s": 60}, visual_findings=findings)


def test_findings_that_are_the_ask_become_advisory():
    calls = []

    def classify(messages):
        calls.append(list(messages))
        return {i: ("a1", "the asked glow/flash")
                for i, m in enumerate(messages) if "FACE" not in m}
    rec = qv.build_verification_record(7, 3, {}, _edl(), {},
                                       asked=classify, **_kw([FOG, JOIN, FACE]))
    open_ = [r["message"] for r in rec["unresolved_findings"]]
    assert open_ == [FACE], open_
    kept = [r for r in rec["advisories"]
            if (r.get("evidence") or {}).get("asked_for")]
    assert {r["message"] for r in kept} == {FOG, JOIN}
    assert all("keep it" in r["repair"] for r in kept)
    assert len(calls) == 1


def test_only_asked_findings_pass_the_record():
    rec = qv.build_verification_record(
        7, 3, {}, _edl(), {}, asked=lambda m: {0: ("a1", ""), 1: ("a1", "")},
        **_kw([FOG, JOIN]))
    assert rec["status"] == "passed", rec["unresolved_findings"]


def test_a_classifier_fault_keeps_every_finding():
    def boom(_m):
        raise RuntimeError("proxy down")
    rec = qv.build_verification_record(7, 3, {}, _edl(), {}, asked=boom,
                                       **_kw([FOG]))
    assert rec["status"] == "repair_required"


def test_no_classifier_changes_nothing():
    rows = [qv._finding("review_finding", "visual_review", FOG,
                        severity="error")]
    assert request_scope.demote_asked(rows, None) is rows


def test_the_model_reads_findings_against_the_asks(monkeypatch):
    seen = {}

    def fake_call(ctx, name, schema, system, content, max_tokens=4000,
                  model=None):
        seen["content"] = content
        assert name == "classify_findings" and "findings" in schema["properties"]
        return {"findings": [
            {"n": 1, "asked": True, "ask": "a1", "why": "the asked glow"},
            {"n": 2, "asked": False, "ask": "", "why": "text on a face"},
            {"n": 3, "asked": True, "ask": "a2", "why": "the kept repeat"},
            {"n": 9, "asked": True, "ask": "a1", "why": "out of range"}]}, {}
    monkeypatch.setattr(asks, "_call", fake_call)
    got = asks.asked_findings(SimpleNamespace(), LEDGER, [FOG, FACE, REPEAT])
    assert got == {0: ("a1", "the asked glow"), 2: ("a2", "the kept repeat")}
    assert "add effects on the main cuts" in seen["content"]
    assert REPEAT in seen["content"]


def test_the_turn_reads_each_finding_once(monkeypatch):
    n = {"calls": 0}

    def fake(ctx, ledger, messages):
        n["calls"] += 1
        return {i: ("a1", "") for i, m in enumerate(messages) if m == FOG}
    monkeypatch.setattr(asks, "asked_findings", fake)
    ctx = SimpleNamespace(ask_ledger=LEDGER)
    classify = agent_tools._asked_classifier(ctx)
    assert classify([FOG, FACE]) == {0: ("a1", "")}
    # the next render re-raises the same lines: read from the turn's cache
    assert classify([FACE, FOG]) == {1: ("a1", "")}
    assert n["calls"] == 1
    assert agent_tools._asked_classifier(SimpleNamespace(ask_ledger=None)) is None
