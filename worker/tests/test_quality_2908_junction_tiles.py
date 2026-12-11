"""p6737 (#2908): set_junction 42 times and render_preview 42 times on the
same five cuts: a transition change had no tile of its own, so the editor
never saw a junction land. verify_plan now puts a tile on each changed cut."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import edl_diff  # noqa: E402


def _edl(fx):
    return {"keep": [[0.0, 24.6]], "fx": fx}


def test_a_changed_junction_gets_a_tile_on_its_cut():
    prev = _edl([{"id": "jn1", "type": "junction", "stage": "junction",
                  "at": 0.73, "style": "zoom_blur", "duration_s": 0.5}])
    new = _edl([{"id": "jn1", "type": "junction", "stage": "junction",
                 "at": 0.73, "style": "dissolve", "duration_s": 0.4},
                {"id": "jn2", "type": "junction", "stage": "junction",
                 "at": 6.12, "style": "whip_right", "duration_s": 0.3}])
    plan = edl_diff.verify_plan(prev, new)
    times = [round(t, 2) for t, _c in plan]
    assert times == [0.73, 6.12]
    assert "dissolve" in plan[0][1] and "whip right" in plan[1][1]


def test_an_unchanged_junction_gets_none_and_a_removed_one_a_hard_cut():
    j = {"id": "jn1", "type": "junction", "stage": "junction", "at": 2.86,
         "style": "dissolve", "duration_s": 0.4}
    assert edl_diff.verify_plan(_edl([j]), _edl([dict(j)])) == []
    plan = edl_diff.verify_plan(_edl([j]), _edl([]))
    assert len(plan) == 1 and "hard cut" in plan[0][1]
