"""Raj Shamani delivery, 9 Dec 2026 (rating cause 1): picture-led styles shipped with no pictures (09 footage-cut,
12 prints, 13 footage-cut). Once research and the depiction ladder are spent, a picture-led style that found fewer
than two pictures is re-chosen; research comes first."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import wf1_short as wf


def test_a_picture_led_style_with_no_pictures_after_research_is_rechosen():
    script = dict(style=dict(id="footage-cut"))
    got = wf.rechoose_style(script, dict(pictures=[]), spent=True)
    assert got == dict(was="footage-cut", now="window", pictures=0) and script["style"]["id"] == "window"


def test_research_comes_first_and_a_supplied_or_speaker_led_film_keeps_its_style():
    script = dict(style=dict(id="prints"))
    assert wf.rechoose_style(script, dict(pictures=[]), spent=False) is None and script["style"]["id"] == "prints"
    assert wf.rechoose_style(script, dict(pictures=[{}, {}, {}]), spent=True) is None
    script = dict(style=dict(id="window"))
    assert wf.rechoose_style(script, dict(pictures=[]), spent=True) is None
