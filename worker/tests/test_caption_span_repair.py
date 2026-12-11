"""Ticket #2738: a caption line with end not after start is repaired, not refused.

Production 8 Dec 2026 (project 6671): the editing model sent 82 manual
caption lines, one of them 43.1-43.1s; add_captions refused the whole call
three times in a row. Zero-length and reversed spans are timing slips the
tool fixes itself, and mode="items" with no items captions the speech.
"""

import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import agent_tools  # noqa: E402


class _Ctx:
    has_main_video = True
    duration = 60.0

    def __init__(self, words=None):
        self._row = {"version": 1, "json": {"keep": [[0, 60]], "effects": {}}}
        self.edit_plan = None
        self.index = {"words": words or []}
        self.writes = 0

    def latest_edl(self):
        return self._row

    def write_edl(self, edl, desc):
        self.writes += 1
        old = self._row["version"]
        self._row = {"version": old + 1, "json": copy.deepcopy(edl)}
        return f"EDL v{old} -> v{old + 1}: {desc}"

    @staticmethod
    def clamp(value):
        return round(min(max(float(value), 0.0), 60.0), 2)


def _items():
    return [
        {"text": "Until February this year", "start": 40.0, "end": 42.9},
        {"text": "after that,", "start": 43.1, "end": 43.1},
        {"text": "I handed it over", "start": 43.6, "end": 45.0},
        {"text": "reversed line", "start": 48.0, "end": 47.0},
        {"text": "last words here", "start": 60.0, "end": 60.0},
    ]


def test_zero_length_and_reversed_items_are_repaired_and_written():
    ctx = _Ctx()
    out = agent_tools.add_captions(ctx, items=_items())

    assert out.startswith("EDL v1 -> v2"), out
    assert "AUTO-CORRECTED CAPTION SPANS" in out
    caps = ctx.latest_edl()["json"]["captions"]
    assert len(caps) == 5
    for c in caps:
        assert c["end"] > c["start"], c
    # zero-length line stops at the next line's start
    assert caps[1]["start"] == 43.1 and caps[1]["end"] == 43.6
    # reversed line is swapped
    assert (caps[3]["start"], caps[3]["end"]) == (47.0, 48.0)
    # a zero-length line at the source end moves back inside it
    assert caps[4]["end"] == 60.0 and caps[4]["start"] < 60.0
    # untouched lines keep their timing
    assert (caps[0]["start"], caps[0]["end"]) == (40.0, 42.9)


def test_mode_items_without_items_captions_the_transcript():
    words = [{"w": "hello", "t0": 1.0, "t1": 1.4},
             {"w": "world.", "t0": 1.5, "t1": 2.0}]
    ctx = _Ctx(words=words)
    out = agent_tools.add_captions(ctx, mode="items")

    assert out.startswith("EDL v1 -> v2"), out
    assert "built from the transcript" in out
    assert ctx.latest_edl()["json"]["captions"]
