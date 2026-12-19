"""The seconds shown are judged, not the clip's label (17 Dec 2026 rating, films 13 and 14).

Film 13 showed stock with a preview watermark (11.3-15.0 s) and film 14 cash printed "FOR MOTION PICTURE USE ONLY"
(6.4-8.0 s). The review saw the money print and still gave the shot 7: its rules called a prop's print text of the
filmed scene and said text never decides ok. The check now says what on the shown frames makes a picture unusable
(a blemish), next to the words spoken in those seconds, and a blemish sends the slot to another window of the clip or
the next candidate; a blemish on every frame of a source leaves that source out of every window.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "_shell"))


class Clock:
    words = [dict(w="That's", t0=0.0, t1=0.3), dict(w="a", t0=0.3, t1=0.4), dict(w="very", t0=0.4, t1=0.7),
             dict(w="high", t0=0.7, t1=1.0), dict(w="paying", t0=1.0, t1=1.4), dict(w="category.", t0=1.4, t1=2.0)]
    segs = [(0.0, 2.0)]


def _check(tmp_path, monkeypatch, answer, review="placement"):
    import placement_check as pc
    path = tmp_path / "money.mp4"
    path.write_bytes(b"fixture")
    monkeypatch.setattr(pc, "evidence", lambda *a: [b"frame-a", b"frame-b"])
    seen = []

    def call(system, content, **kwargs):
        seen.append((system, json.loads(content[0]["text"])))
        return json.dumps({"placements": [dict(id=0, **answer)]}), {}
    rec = dict(path=str(path), src=[4.45, 6.05], source=dict(url="https://www.youtube.com/watch?v=money", channel="Money"))
    kept, report = pc.check([[0, 48, "clip", "insane amount of money", rec]], {"segments": [{"say": "That's a very high paying category."}]},
                            Clock(), str(tmp_path), "unused", call=call, review=review)
    return kept, report, seen


def test_a_prop_print_on_the_seconds_shown_sends_the_slot_on_however_well_it_fits(tmp_path, monkeypatch):
    kept, report, seen = _check(tmp_path, monkeypatch, dict(
        ok=True, fit=7, reason="Stacks of bills illustrate a high-paying category.", fault="none",
        blemish="bills printed FOR MOTION PICTURE USE ONLY", blemish_whole=False))
    row = report["placements"][0]
    assert kept == [] and row["ok"] is False and row["fault"] == "blemish"
    assert row["blemish"] == "bills printed FOR MOTION PICTURE USE ONLY" and row["blemish_whole"] is False
    system, shown = seen[0]
    # the model is asked for it, and sees the words spoken in exactly those seconds beside the frames
    assert "blemish" in system and "watermark" in system
    assert shown["spoken_slice"] == "That's a very high paying category."


def test_a_composed_review_blemish_is_its_own_fault_not_a_reframe(tmp_path, monkeypatch):
    _, report, _ = _check(tmp_path, monkeypatch, dict(ok=True, fit=5, reason="team meeting", fault="none",
                                                      blemish="stock preview watermark across the frame",
                                                      blemish_whole=True), review="composed")
    row = report["placements"][0]
    assert row["ok"] is False and row["fault"] == "blemish" and row["blemish_whole"] is True


def test_a_clean_picture_keeps_its_place(tmp_path, monkeypatch):
    kept, report, _ = _check(tmp_path, monkeypatch, dict(ok=True, fit=7, reason="money", fault="none", blemish=""))
    assert len(kept) == 1 and report["placements"][0]["fault"] == "none"


def test_a_source_blemished_on_every_frame_leaves_every_window():
    import wf1_coverage
    coverage = dict(windows=[dict(first=0, last=2), dict(first=3, last=5), dict(first=6, last=8)],
                    blocked_sources=[dict(window=1, source="https://stock.example/clip", why="earlier")])
    added = wf1_coverage.block_blemished(coverage, [
        dict(source="https://stock.example/clip", blemish="preview watermark", blemish_whole=True),
        dict(source="https://stock.example/other", blemish="timecode in one corner", blemish_whole=False)])
    assert sorted((r["window"], r["source"]) for r in coverage["blocked_sources"]) == [
        (0, "https://stock.example/clip"), (1, "https://stock.example/clip"), (2, "https://stock.example/clip")]
    assert len(added) == 2 and all(r["why"].startswith("blemish:") for r in added)


def test_a_blemished_window_takes_its_next_candidate_in_the_film(tmp_path):
    """The engine's own proposals skip a source blocked for a window, so the next candidate (another source, or a
    fresh slice when one exists) fills the slot."""
    import wf1_coverage
    coverage = dict(windows=[dict(first=0, last=2, t0=0.0, t1=2.0, name="money", external=True)], words=[])
    wf1_coverage.block_blemished(coverage, [dict(source="https://stock.example/clip", blemish="watermark", blemish_whole=True)])
    assert {(b["window"], b["source"]) for b in coverage["blocked_sources"]} == {(0, "https://stock.example/clip")}


def test_an_illustrative_example_of_a_kind_of_person_is_never_a_blemish(tmp_path, monkeypatch):
    """19 Dec, Raj 09 remake: a stage storyteller under "I'm not the best storyteller" and a group recording a podcast
    under "multiple podcast recordings" were called a wrong person and lost their windows."""
    _, _, seen = _check(tmp_path, monkeypatch, dict(ok=True, fit=7, reason="ok", fault="none", blemish=""))
    system = seen[0][0]
    assert "genuine example of a kind of person" in system and "never a blemish" in system
