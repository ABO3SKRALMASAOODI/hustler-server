"""The stops of the first Marketing batch on fix-76/77/78 (wf2-12171312-c5eab64d, 17 Dec 2026): 2 films delivered, 5
stopped where the workflow could have carried on to a film. Each test fails on the code that made the batch (offline:
no model, no stack, no render).

1. 8a4af3, supply: FileNotFoundError .../edl/v024.json. The browser's close hung after the export was downloaded; the
   frozen-drive watchdog ended the process before the session's EDL snapshots were written.
2. e45807, script: "the session failed: job_failed x6" beside a delivered export (the preview failures themselves are
   worker/tests/test_fetch_still_loopable.py).
3. 5b6622, script: "the session failed: hang": the turn answered at its limit and the driver missed the answer.
4. 8e5851 / a08b31, script: no turn's export showed everything typed in three asks; the film stopped.
"""
import inspect
import json
import os
import sys

import pytest

import studio as S
from test_follow_up import S1, F1, F2, Ctx, Reached, a_record, idea, to_the_writer
from test_proof import P

RUNNER = os.environ.get("TEST_GAUNTLET_RUNNER") or os.path.join(P.G, "runner")   # a copy, to test another driver


def _drive():
    if not os.path.isfile(os.path.join(RUNNER, "drive.py")):
        pytest.skip("the Gauntlet runner is not on this machine")
    sys.path.insert(0, RUNNER)
    os.environ.setdefault("GAUNTLET_CORPUS", os.path.join(P.G, "corpus"))
    import drive
    return drive


# ----------------------------------------------------------------- 1. 8a4af3: the EDL snapshot

def test_supply_reads_the_exports_edl_from_the_sessions_turn_or_the_stack_when_its_snapshot_is_missing(tmp_path, monkeypatch):
    ctx = Ctx(tmp_path)
    rec = a_record(ctx, "i0", [S1])
    rdir = os.path.dirname(rec["exports"][0]["file"].replace("/exports", ""))
    rpath = os.path.join(rdir, "record.json")
    os.makedirs(os.path.join(rdir, "edl"))                                  # empty, as the frozen session left it
    ex = dict(rec["exports"][-1], edl_version=24)
    live = P.live_dir(ctx, rec["sid"])
    os.makedirs(os.path.join(live, "turn_1", "edl"))
    P.jsave(os.path.join(live, "turn_1", "edl", "v024.json"), dict(keep=[[0.0, 24.2]], overlays=[]))
    assert P.record_edl(rpath, ex)["keep"] == [[0.0, 24.2]]
    assert os.path.isfile(os.path.join(rdir, "edl", "v024.json"))         # kept beside the record from now on
    # no turn copy: the batch stack's database still holds the version
    P.jsave(rpath, dict(rec, run="wf2-batch"))
    P.jsave(os.path.join(rdir, "journey.json"), dict(steps=[dict(name="upload", project=7)]))
    asked = []
    monkeypatch.setattr(P, "stack_edl", lambda run, pid, v: asked.append((run, pid, v)) or dict(keep=[[1.0, 9.0]]))
    assert P.record_edl(rpath, dict(ex, edl_version=25))["keep"] == [[1.0, 9.0]] and asked == [("wf2-batch", 7, 25)]
    assert P.export_edl(dict(ex, edl_version=25))["keep"] == [[1.0, 9.0]]


def test_a_browser_close_that_hangs_after_the_session_is_saved_ends_the_run_as_done(monkeypatch):
    D = _drive()
    clock = [0.0]

    class Log:
        doc, beat, closing, saved = dict(state="done", failures=[]), 0.0, True, []

        def save(self):
            self.saved.append(dict(self.doc))

        def fail(self, kind, detail, step=None):
            self.doc["failures"].append(dict(kind=kind))

        def t(self):
            return clock[0]

    def tick(_s):
        clock[0] += 400
    monkeypatch.setattr(D.time, "sleep", tick)
    monkeypatch.setattr(D, "awake", lambda: clock[0])

    def exit_(code):
        raise SystemExit(code)
    monkeypatch.setattr(D.os, "_exit", exit_)
    log = Log()
    with pytest.raises(SystemExit) as e:
        D.Log._watch_frozen(log)
    assert e.value.code == 0 and log.doc["state"] == "done" and not log.doc["failures"]
    assert log.doc["close_frozen_s"] >= 700
    # the session's own record (EDLs, work clock) is written before the close that can hang
    src = inspect.getsource(D.Replay.run)
    assert src.index("before_close") < src.index("log.closing = True") < src.index("ctx.close()")
    assert "self.snap_edl(v and v[\"version\"])" in inspect.getsource(S.drive)


def test_a_session_whose_browser_froze_before_any_export_is_driven_again(tmp_path):
    run = tmp_path / "run"
    sdir = run / "sessions" / "s1"
    sdir.mkdir(parents=True)
    frozen = dict(kind="runner_crash", detail="drive frozen: no browser step or state for 715 s (a browser call never returned)")
    (sdir / "journey.json").write_text(json.dumps(dict(state="crashed", failures=[frozen])))
    retried = {}
    assert S.frozen_again(str(run), "s1", retried) and not sdir.exists() and (run / "sessions" / "s1.frozen1").is_dir()
    sdir.mkdir()
    (sdir / "journey.json").write_text(json.dumps(dict(state="crashed", failures=[frozen], exports=[dict(tag="ask1")])))
    assert not S.frozen_again(str(run), "s1", retried)                 # an export exists: it is judged as it is


# ----------------------------------------------------------------- 2. e45807: an export beside failed preview jobs

def test_an_export_is_judged_by_what_it_shows_not_by_the_preview_jobs_that_failed_beside_it(tmp_path, monkeypatch):
    ctx = Ctx(tmp_path)
    rec = a_record(ctx, "i0", ["Make it a vertical short with bold captions, cut the pauses"])
    rec["failures"] = [dict(kind="job_failed", step="request 1", detail="preview 77: ffmpeg failed (exit 8): ... Option loop not found")] * 6
    monkeypatch.setattr(P, "frames", lambda path, times, w=288: [None] * len(times))
    monkeypatch.setattr(P, "spoken", lambda rec, ex: (None, None))
    monkeypatch.setattr(P, "export_edl", lambda ex: {})
    monkeypatch.setattr(P, "source_look", lambda *a, **k: {})
    monkeypatch.setattr(P, "look_line", lambda look: "")
    got = dict(elements=[dict(asked="a vertical short", ask=1, visible=True), dict(asked="bold captions", ask=1, visible=True)],
               all_visible=True, after=[3, 6], defects=[])
    monkeypatch.setattr(P, "ask", lambda *a, **k: (got, dict(stage="export check")))
    chk = P.export_check(ctx, rec, rec["asks"][0]["text"], [])
    assert chk["ok"] is True and chk["v"] == P.CHECK_V and len(chk["failed_beside"]) == 6


# ----------------------------------------------------------------- 3. 5b6622: a turn that answered at its limit

def test_a_turn_whose_jobs_end_at_its_limit_is_settled_by_its_answer_not_recorded_as_a_hang(monkeypatch):
    D = _drive()
    clock = [0.0]
    answer = dict(id=9, content="The short now runs 23.8 seconds ...", meta={})

    class Page:
        def wait_for_timeout(self, ms):
            clock[0] += ms / 1000.0

        def reload(self, **k):
            pass

    class Fake:
        log = type("L", (), dict(state=lambda *a: None, doc=dict(ui_errors=[]), t=lambda s: clock[0]))()
        page, _reloaded_at, _shed_t0 = Page(), 0.0, 0.0

        def shed_webkit_memory(self):
            return False

        def ui(self):
            return dict(ta_disabled=clock[0] < 3190)       # the composer opens a few seconds after the last job ends

        def open_jobs(self):
            return [dict(type="agent_turn", state="running", progress=int(clock[0]))] if clock[0] < 3174 else []

        def queued_behind_other(self, jobs):
            return False

        def project(self):
            return True

        def assistant_after(self, since):
            return [answer] if clock[0] >= 3174 else []

        is_answer = staticmethod(D.Replay.is_answer)
        _still_working = staticmethod(D.Replay._still_working)
    monkeypatch.setattr(D, "awake", lambda: clock[0])
    reply, secs, seen = D.Replay.wait_settled(Fake(), "request 2", 0, 0, 2700)
    assert reply is answer and not seen.get("timed_out")


# ----------------------------------------------------------------- 4. 8e5851 / a08b31: the best export, honestly claimed

def test_with_no_turn_showing_everything_typed_the_film_takes_the_best_export_for_the_sentences_it_delivered(tmp_path, monkeypatch):
    ctx = Ctx(tmp_path)
    seen = to_the_writer(monkeypatch)
    rec = a_record(ctx, "i0", [S1, F1, F2])
    for e in rec["exports"]:
        os.makedirs(os.path.dirname(e["file"]), exist_ok=True)
        open(e["file"], "wb").close()
    live = P.live_dir(ctx, rec["sid"])
    os.makedirs(live)
    shas = [e["sha256"] for e in rec["exports"]]

    def chk(sha, els, defects):
        return dict(ok=False, v=P.CHECK_V, stack_v=P.STACK_V, why="not visible", all_visible=False, defects=defects,
                    elements=[dict(asked=a, ask=n, visible=v) for a, n, v in els], export=dict(tag="final", sha256=sha))
    # turn 1 showed the first sentence whole and ended on the next speaker; turn 2 did that and the follow-up but drifted
    # the crop; turn 3 asked for a colour match it never made (8e5851's three checks)
    P.jsave(os.path.join(live, "check_1.json"), chk(shas[0], [("pictures", 1, True)], ["ends on the other speaker's word"]))
    P.jsave(os.path.join(live, "check_2.json"), chk(shas[1], [("pictures", 1, True), ("end before his turn", 2, True)],
                                                  ["the crop drifts so he sits against the right edge at 6.9 s"]))
    P.jsave(os.path.join(live, "check_3.json"), chk(shas[2], [("pictures", 1, True), ("end before his turn", 2, True),
                                                                ("colour match the inserts", 3, False)],
                                                  ["the inserts are monochrome sepia"]))
    monkeypatch.setattr(P, "record", lambda ctx, idea, k, ask_text: rec)
    monkeypatch.setattr(P, "export_check", lambda *a, **k: pytest.fail("the session's own checks are read"))
    with pytest.raises(Reached):
        P.script(ctx, dict(ideas=[idea(0)]))
    st = json.load(open(tmp_path / "script_state.json"))["i0"]
    assert st["ok"] is True and st["delivered_best"] and st["asks"] == [S1, F1]
    assert st["record"].endswith("record_delivered.json") and st["check"]["delivered"] == dict(turn=2, sentences=2, typed=3)
    rc = seen["rc"]
    assert rc["typed"] == S1 and [f["typed"] for f in rc["follow_ups"]] == [F1]           # the colour match is not claimed
    assert rc["exports"][-1]["sha256"] == shas[1]
    note = json.loads(open(os.path.join(os.path.dirname(ctx.run_dir), "product-lane.jsonl")).read().splitlines()[-1])
    assert note["delivered"] == [S1, F1] and note["typed"] == [S1, F1, F2] and "drifts" in note["defects"][0]
    # nothing delivered even the first sentence: the batch records a different sentence (the old error stands)
    ctx2 = Ctx(tmp_path / "b")
    rec2 = a_record(ctx2, "i0", [S1])
    os.makedirs(os.path.dirname(rec2["exports"][0]["file"]))
    open(rec2["exports"][0]["file"], "wb").close()
    os.makedirs(P.live_dir(ctx2, rec2["sid"]))
    P.jsave(os.path.join(P.live_dir(ctx2, rec2["sid"]), "check_1.json"), chk(rec2["exports"][0]["sha256"], [("pictures", 1, False)], []))
    monkeypatch.setattr(P, "record", lambda ctx, idea, k, ask_text: rec2)
    with pytest.raises(RuntimeError, match="no recording delivered"):
        P.script(ctx2, dict(ideas=[idea(0)]))
