"""p6842 #2116: re-cuts of the upload's own frames do not outrank pictures from outside it, and the
comparison records why it chose (15 Dec 2026). Numbers are p6842's own measurements (job 145461)."""
import first_cut_floor as F

CANDIDATE = {"class": "edited", "shots_added": 0, "unmatched_pct": 0.0, "program_s": 46.89,
             "camera_moves_added": 2, "taste": {"sound_times": [0.92], "off_edit_steps": 0}}
FLOOR = {"class": "edited", "shots_added": 0, "unmatched_pct": 3.3, "program_s": 20.22,
         "camera_moves_added": 7, "taste": {"sound_times": [], "off_edit_steps": 0}}


def test_outside_pictures_win_with_a_reason():
    won, why = F.prefer_floor_why(CANDIDATE, FLOOR)
    assert won and "outside the upload" in why


def test_a_candidate_with_its_own_outside_pictures_is_kept():
    won, why = F.prefer_floor_why(dict(CANDIDATE, unmatched_pct=4.0), FLOOR)
    assert not won and why


def test_a_raw_floor_never_wins():
    assert not F.prefer_floor(CANDIDATE, dict(FLOOR, **{"class": "trim_only"}))
