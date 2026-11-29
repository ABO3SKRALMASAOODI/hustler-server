import pytest
from cut_rhythm import plan


def test_ninety_minute_recap_uses_real_windows_across_all_passages():
    index = {"shots": [{"start": n, "end": n+3} for n in range(0, 5400, 3)]}
    keep = plan(index, [[0, 5400]], 1500., 1.5)
    assert len(keep) == 1000
    assert sum(b-a for a,b in keep) == pytest.approx(1500)
    assert all(b-a == pytest.approx(1.5) for a,b in keep)
    assert all(a > prev for (_,prev),(a,_) in zip(keep,keep[1:]))
    assert keep[-1][1] > 5395


def test_story_ranges_omit_excluded_scene_and_account_for_speed():
    speed = [{"start": 0, "end": 12, "factor": 2}]
    keep = plan({}, [[0,12],[18,24]], 6, 1.5, speed)
    assert len(keep) == 4
    assert all(b <= 12 or a >= 18 for a,b in keep)
    assert sum((b-a)/(2 if b<=12 else 1) for a,b in keep) == pytest.approx(6)
