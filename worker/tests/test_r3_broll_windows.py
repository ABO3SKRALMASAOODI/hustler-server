"""source_broll places a moment it can place: at its time when free, else at the nearest free window
(gate R3, p5591/p5737: overlaps and unknown words came back REJECTED)."""
import types

import pytest

from tools_ext import broll_tools as bt


def _w(m, taken, prog=22.5, word=None, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(bt, "_find_word", lambda edl, index, w, at: word)
    return bt._moment_window(types.SimpleNamespace(index={}), {"keep": [[0, prog]]}, m, prog, taken)


def test_an_overlapping_moment_slides_to_the_nearest_free_window():
    s, e, _b = _w({"at": 1.0, "duration_s": 2.4}, [(0.8, 3.2)])
    assert s == pytest.approx(3.2) and e == pytest.approx(5.6)


def test_a_moment_past_the_end_slides_back_to_fit():
    s, e, _b = _w({"at": 21.9, "duration_s": 2.4}, [])
    assert e == pytest.approx(22.5) and s == pytest.approx(20.1)


def test_a_word_outside_the_kept_transcript_falls_back_to_its_time(monkeypatch):
    s, _e, bind = _w({"word": "Piastri", "at": 6.0}, [], word=None, monkeypatch=monkeypatch)
    assert s == pytest.approx(6.0) and bind is None


def test_only_a_fully_covered_programme_has_no_window():
    with pytest.raises(ValueError):
        _w({"at": 5.0}, [(0.8, 22.5)])
