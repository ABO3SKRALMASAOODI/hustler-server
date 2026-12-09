"""Raj Shamani delivery, 9 Dec 2026 (rating cause 5): films opened mid-thought or on a stutter (04, 05, 08, 15) and
closed before the turn (18, 20), because the window's edges were the selection's sentence breaks. A model now reads
the edges and moves them; the code only keeps the clock and a short's length."""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
import wf1_edges

TEXT = ("an example. I I I posted 400 reels in 90 days. And I went from zero to 300K followers. That was the bet. "
        "Then I stopped posting for two weeks and nothing happened. So consistency beats talent. and then we").split()


def words():
    return [(100.0 + i * 0.8, w) for i, w in enumerate(TEXT)]


def reader(answer, seen):
    def ask(system, content, **k):
        seen.append(json.loads(content))
        return json.dumps(answer), {}
    return SimpleNamespace(ask=ask, json_block=json.loads)


def test_a_fragment_and_stutter_at_the_opening_and_a_trailing_restart_are_cut_where_the_model_reads_them():
    w = words()
    start = next(t for t, x in w if x == "posted") - 0.8            # the clean "I" after the stutter
    end = next(t for t, x in w if x == "talent.")
    seen = []
    answer = {"opening": {"stands_alone": False, "hooks": False, "why": "'an example' of nothing; a stutter", "start": start},
              "close": {"lands": False, "why": "trails into the next thought", "end": end}}
    t0, t1, rec = wf1_edges.design(w, 99.8, w[-1][0] + 0.5, {"title": "400 Reels"}, reader(answer, seen), [])
    assert rec["changed"] and abs(t0 - (start - 0.2)) < 1e-6 and end < t1 < end + 1.5
    assert rec["hook_line"].startswith("I posted 400 reels") and rec["close_line"] == "So consistency beats talent."
    assert seen[0]["opening_words"][0].endswith("an") and seen[0]["lines"]


def test_edges_the_model_finds_sound_are_kept_and_an_unusable_answer_keeps_the_chosen_window():
    w = words()
    t0, t1, rec = wf1_edges.design(w, 99.8, 130.4, {}, reader({"opening": {"stands_alone": True, "hooks": True, "start": 100.0},
                                                               "close": {"lands": True, "end": 129.6}}, []), [])
    assert (t0, t1) == (99.8, 130.4) and not rec["changed"]
    t0, t1, rec = wf1_edges.design(w, 99.8, 121.0, {}, SimpleNamespace(ask=lambda *a, **k: ("no json", {}), json_block=json.loads), [])
    assert (t0, t1) == (99.8, 121.0) and not rec["changed"]


def test_an_edge_that_would_leave_less_than_a_short_keeps_the_other_edge():
    w = words()
    end = next(t for t, x in w if x == "That")
    t0, t1, rec = wf1_edges.design(w, 99.8, 121.0, {}, reader({"opening": {"start": 104.0}, "close": {"end": end}}, []), [])
    assert t1 - t0 >= 18.0 or not rec["changed"]


def test_the_script_stage_designs_its_edges():
    src = open(os.path.join(os.path.dirname(__file__), "wf1_short.py")).read()
    assert "wf1_edges.design(context, t0, t1, idea, llm, spend)" in src and "edges=edges" in src
