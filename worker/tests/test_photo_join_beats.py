from agent_tools import _align_photo_joins
from score import asks


def test_measured_panel_joins_preserve_order_and_duration():
    edl = {"inserts": [{"id": i, "kind": "image", "at_output_s": i * 3., "duration_s": 3.} for i in range(7)]}
    beats = [i * .52 + .13 for i in range(41)]
    joins = _align_photo_joins(edl, beats, .35)
    assert len(joins) == 6
    assert all(min(abs(j - b) for b in beats) <= .005 for j in joins)
    assert round(sum(p["duration_s"] for p in edl["inserts"]), 2) == 21
    assert "analyze_music" in asks.editor_note({"asks": [], "cut_to_track": True})


def test_followup_retains_the_planned_music_relationship():
    direction = {"instruction": "time panels to this track", "timing": "cut_picture_to_track"}
    ledger = asks.settle({"soundtrack_direction": direction}, {})
    assert ledger["cut_to_track"]
    assert ledger["soundtrack_direction"] == direction
    assert not asks.settle({"soundtrack_direction": {"timing": "independent"}}, {})["cut_to_track"]
