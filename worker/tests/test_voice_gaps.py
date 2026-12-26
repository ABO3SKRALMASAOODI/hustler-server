"""Pause trimming never removes a voice the transcript missed (p6936, #3620).

A 17-minute Bengali cartoon: the transcriber timed some words short and missed others, so the gaps between its
words held speech. The first cut kept "should" and lost the "not" after it, and removed "he said" and nearly all
of "look".
"""
from copy import deepcopy

import numpy as np

import agent_tools
import voice_gaps


class Context:
    duration = 20.0
    index = {"video": {"duration": 20.0, "fps": 25}, "silences": [[0.0, 0.95], [1.75, 2.25], [2.65, 5.95], [6.85, 20.0]],
             "words": [{"w": "you", "t0": 1.0, "t1": 1.3}, {"w": "should", "t0": 1.4, "t1": 1.7},
                       # "not" is said at 2.3-2.6 s and the transcript has no word for it
                       {"w": "go", "t0": 6.0, "t1": 6.3}, {"w": "there", "t0": 6.4, "t1": 6.8}]}
    edl = {"keep": [[0.5, 7.5]]}

    def latest_edl(self):
        return {"version": 1, "json": deepcopy(self.edl)}

    def write_edl(self, edl, description):
        self.edl = deepcopy(edl)
        return "EDL v2"

    def cut_sound_source(self):
        return "/sound.wav"


def test_a_gap_keeps_the_voice_the_transcript_missed(monkeypatch):
    monkeypatch.setattr(voice_gaps, "_decode", lambda src, a, b: np.ones(int((b - a) * 16000), dtype="float32"))
    monkeypatch.setattr(voice_gaps, "_voices", lambda samples, lo: [(2.3, 2.6)])
    ctx = Context()
    res = agent_tools.cut_silences(ctx, min_silence_s=0.3, padding_s=0.08)
    assert res.startswith("EDL v"), res
    keep = ctx.edl["keep"]
    assert any(a <= 2.3 and b >= 2.6 for a, b in keep)                # "not" is in the film
    assert not any(a < 4.0 < b for a, b in keep)                       # the voiceless part of the gap is cut
    assert any(a <= 1.4 and b >= 1.7 for a, b in keep) and any(a <= 6.0 and b >= 6.8 for a, b in keep)
    assert "a voice sounds that the transcript has no word for" in res


def test_spare_takes_each_voice_and_its_padding_out_of_the_cuts():
    cuts, spared = voice_gaps.spare([[10.0, 12.0], [20.0, 21.0]], [(10.8, 11.3)], 0.08)
    assert cuts == [[10.0, 10.72], [11.38, 12.0], [20.0, 21.0]] and spared == 0.66


def test_unreadable_sound_leaves_the_cuts_and_says_so():
    assert voice_gaps.voiced(None, [[1.0, 2.0]]) is None
    assert voice_gaps.voiced("/x", [[1.0, 2.0]], decode=lambda *a: (_ for _ in ()).throw(OSError("gone"))) is None
