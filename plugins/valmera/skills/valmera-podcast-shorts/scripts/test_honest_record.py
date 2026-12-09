"""Raj Shamani delivery, 9 Dec 2026 (rating cause 10): the README called all 21 films 'at or over the bar (7 of 10)'
from the selection's story grade, 4 films had no picture and holds ran to 32 s, and checks passed films with 0
pictures. The record now carries the edit's own measures and they decide checks.ok; the README reports them."""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
import wf1_short as wf


def test_a_film_that_holds_the_speaker_past_the_bar_or_has_no_pictures_fails_its_check():
    measured = dict(cuts=12, cuts_per_10s=2.16, longest_hold_s=20.2, seconds=55.47, holds=[[6.7, 26.9]])
    got = wf.film_check(measured, [], "footage-cut")
    assert got["ok"] is False and got["longest_hold_s"] == 20.2 and got["holds_over_bar"] == [[6.7, 26.9]]
    assert any("20.2 s" in p for p in got["problems"]) and any("0 pictures" in p for p in got["problems"])


def test_a_hold_the_plan_kept_on_his_face_and_short_holds_pass():
    words = [dict(w=str(i), start=float(i), end=i + 0.8) for i in range(60)]
    measured = dict(longest_hold_s=9.0, holds=[[10.0, 19.0], [30.0, 36.0]])
    got = wf.film_check(measured, [{}] * 9, "footage-cut", face_holds=[dict(first=10, last=19)], words=words)
    assert got["ok"] is True and got["face_holds"] == 1 and got["holds_over_bar"] == []


def test_the_readme_reports_each_films_measures_and_never_calls_a_story_grade_the_films_bar():
    src = open(os.path.join(os.path.dirname(__file__), "podcast.py")).read()
    assert "at or over the bar ({sel.get('bar'):g} of 10): {len(sel['moments'])}" not in src
    assert "Longest hold" in src and "Checks" in src and "longest_hold_s" in src
