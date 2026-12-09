"""Raj Shamani delivery, 9 Dec 2026 (rating cause 9): a composed check that rejected a picture a second time gave its
window to the speaker and nothing took its place (films 02, 08, 17). A finding now repairs: the window is searched
again with the check's own reasons, then goes down its depiction ladder, and only with nothing left is it the
speaker's."""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))


def _pack(tmp_path, rungs):
    windows = [dict(name=f"w{i}", must_show="x", t0=i, t1=i + 1, rung=0,
                    depictions=[dict(name=f"kind {k}", must_show=f"any kind {k}", video_searches=["s"]) for k in range(rungs)])
               for i in range(3)]
    (tmp_path / "pack.json").write_text(json.dumps(dict(pack=dict(coverage=dict(windows=windows)), record={})))


def test_a_rejected_window_is_searched_again_with_the_reasons_then_takes_its_next_rung(tmp_path, monkeypatch):
    import wf1_short as wf
    _pack(tmp_path, rungs=2)
    ctx = SimpleNamespace(supply=str(tmp_path), run_dir=str(tmp_path), log=lambda _: None)
    monkeypatch.setattr(wf, "_repair_window_boundaries", lambda *args: None)
    monkeypatch.setattr(wf.wf3, "load_pack", lambda c: json.load(open(os.path.join(c.supply, "pack.json")))["pack"])
    descended = []
    monkeypatch.setattr(wf, "descend", lambda c, script, pack, missing: descended.append(list(missing)) or True)
    sc = dict(beats=dict(pictures=[dict(path="/w/c.mp4", origin="/c.mp4", window=2)]), spend=[])
    why = "another creator's profile under 'my 300K followers'; search for a phone scrolling Reels with no account shown"
    finding = dict(placements=[dict(id=0, ok=False, fault="contradiction", reason=why)])
    steps = []
    for _ in range(4):
        wf._rebuild_rejected(ctx, {}, sc, finding, defer=True)
        steps.append([r["fault"] for r in wf.current_rejections(str(tmp_path))][-1])
    assert steps == ["contradiction", "research", "rung-1", "speaker"]
    assert sc["beats"]["research_windows"] == [2] and descended == [[2]]
    stored = json.load(open(tmp_path / "pack.json"))["pack"]["coverage"]["windows"][2]
    assert stored["rejected_for"] == [why]
    assert "already rejected here" in wf.rejected_note(stored) and why in wf.rejected_note(stored)
