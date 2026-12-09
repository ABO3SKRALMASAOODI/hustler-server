"""A narrated story's music changes section with the story (coherence round 5, 9 Dec 2026).

The independent rater on the round-4 Walkman: "the music is one unchanged 'open' section from 0 to 88.9 s, across the
setback (40.74) and the turn (48.0)"; its plan carried one open segment, peak_before_turn 12, and the seat of the bed
kept a quarter of the song's own contrast (swing 6.6 dB to 1.8 dB). The cause: the story's setback and turn reached
the music only as the build's length, and the arc run laid one stretch to the build. The scene's own beat sheet
(music_marks.beats) now gives the arrangement its sections: the song thins under the setback, its entrance lands on
the turn, it climbs into the payoff, and the seat keeps the thinning and the payoff audible. Signal only: a synthetic
bar map shaped like the Walkman's track (a quiet intro, a first theme, an entrance at bar 25, a climb, an outro)."""
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from score import music as MU  # noqa: E402

BAR_S = 1.8461
# bar levels (dB) of a cue like "Epic Uplifting": intro, first theme, an entrance at 16, the bars that lead into the big
# entrance at 25, a long climb to its top around 50, an outro
LEVELS = [-16.6, -24.4, -25.1, -22.6, -17.4, -23.4, -24.4, -22.6, -16.4, -19.9, -20.2, -19.1, -15.1, -18.0, -19.0, -18.6,
          -14.0, -16.1, -14.3, -14.2, -13.7, -14.4, -15.1, -16.5, -17.0, -11.5, -12.9, -12.4, -12.9, -12.2, -12.7, -12.3,
          -13.0, -11.6, -11.2, -11.3, -11.8, -11.0, -11.2, -11.2, -11.8, -10.3, -11.2, -9.9, -10.3, -10.2, -10.8, -10.7,
          -10.8, -10.0, -9.5, -10.1, -9.5, -10.2, -10.3, -11.0, -11.7, -18.1, -26.9, -18.4, -24.4, -25.1, -23.9, -18.9,
          -23.5, -24.4, -24.5, -19.9, -36.4]
ENTRIES = (16, 25)
SECTIONS = (9, 16, 24, 57)


def _song():
    k = np.asarray(LEVELS, np.float64)
    lo, hi = np.percentile(k, 10), np.percentile(k, 95)
    part = np.digitize(k, [-20.0, -14.0])
    rng = np.random.default_rng(5)
    n = len(k)
    sim = 0.35 + 0.45 * (part[:, None] == part[None, :]) + 0.05 * rng.random((n, n))
    sim = (sim + sim.T) / 2
    np.fill_diagonal(sim, 1.0)
    bars = [{"i": i, "t0": 1.26 + i * BAR_S, "t1": 1.26 + (i + 1) * BAR_S, "k": float(x), "low": float(x) - 6.0,
             "hit": 6.0 if i in ENTRIES else 1.0, "voc": 0.0, "e": float(np.clip((x - lo) / max(hi - lo, 1e-6), 0, 1)),
             "windup": False, "sec": None, "sec_start": i in SECTIONS, "drop": i in ENTRIES} for i, x in enumerate(k)]
    return {"dur_s": 1.26 + n * BAR_S, "bpm": 130.0, "beat_s": BAR_S / 4, "bar_s": BAR_S, "steady": True, "bars": bars,
            "sim": sim.tolist(), "drops": [], "gaps": [], "sections": []}


def _marks(sections=True):
    words = [(t, t + 0.35) for t in np.arange(0.2, 104.0, 0.45)]
    m = {"dur_s": 105.37, "words": words, "cuts": [], "landings": [], "accents": [], "turn_s": 48.0, "payoff_s": 94.46,
         "end_hit_s": None, "quiet": [], "arc": True, "turn_drop": True,
         "story_arc": {"setup": "low", "build": "mid", "payoff": "high", "close": "low"}}
    if sections:
        m["sections"] = {"setback": 40.74, "turn": 48.0}
    return m


def test_the_song_thins_under_the_setback_and_enters_on_the_turn():
    plan = MU.arrange(_song(), _marks(), profile=MU.profile_for("stories"))
    assert plan["ok"]
    roles = [(s["role"], s["film"][0]) for s in plan["segments"]]
    assert [r for r, _ in roles][:3] == ["open", "thin", "lift"], roles
    assert abs(plan["thin_at"] - 40.74) <= 0.6 * BAR_S                   # the setback's bar line, at the lead's own tempo
    assert abs(plan["lift_at"] - 48.0) < 0.02 and plan["lift_is"] == "entrance"
    lift = next(b for b in plan["bars_played"] if b["role"] == "lift")
    assert lift["bar"] == 25                                             # the song's own entrance plays on the turn
    seq = [b["bar"] for b in plan["bars_played"]]
    assert len(seq) == len(set(seq))                                     # never a bar twice
    a = plan["arc"]
    assert a["peak_before_turn"] == 0 and a["lift_db"] >= 4.0 and a["rise_db"] >= 9.0, a
    assert plan["drop_at"] is not None and abs(plan["drop_at"] - 94.46) < 0.05
    assert all(abs(s["tempo"] - 1.0) <= MU.STRETCH_MAX + MU.SECTION_SLACK + 1e-4 for s in plan["segments"])


def test_a_film_without_the_storys_sections_is_arranged_as_before():
    plan = MU.arrange(_song(), _marks(sections=False), profile=MU.profile_for("stories"))
    assert plan["ok"] and plan["thin_at"] is None and plan["lift_at"] is None
    assert {b["role"] for b in plan["bars_played"]} <= {"open", "groove", "build", "drop", "post"}


def test_the_scenes_beat_sheet_reaches_the_arrangement():
    l1 = {"fps": 30, "dur_f": 900, "items": [], "music_marks": {"beats": {"hook": 0.2, "setback": 12.4, "turn": 15.1, "payoff": 24.0}}}
    marks = MU.marks_from_l1(l1, index={"words": []})
    assert marks["sections"] == {"setback": 12.4, "turn": 15.1}
    assert "sections" not in MU.marks_from_l1({"fps": 30, "dur_f": 900, "items": []}, index={"words": []})


def test_the_seat_keeps_the_thinning_and_the_turns_lift_audible():
    """seat_programme_bed holds the bed at a quarter of the song's own contrast; the story's sections ride on top of it:
    the setback 5 dB under, back on the turn, the payoff over the rest. A plan without sections seats as before."""
    sr = MU.SR
    dur = 60.0
    t = np.arange(int(dur * sr)) / sr
    tone = (0.05 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    voice = (0.12 * np.sin(2 * np.pi * 180 * t)).astype(np.float32)
    marks = {"words": [(x, x + 0.4) for x in np.arange(0.2, 58.0, 0.5)]}
    plan = {"end_hit_s": 58.0, "thin_at": 20.0, "lift_at": 28.0, "drop_at": 45.0}

    def lv(x, a, b):
        y = x[int(a * sr):int(b * sr)]
        return 10 * np.log10(np.mean(np.square(y, dtype=np.float64)))
    flat = np.column_stack([tone, tone])
    MU.seat_programme_bed(flat, voice, marks, dict(end_hit_s=58.0))
    bed = np.column_stack([tone, tone])
    rep = MU.seat_programme_bed(bed, voice, marks, plan)
    assert rep["sections_db"] == {"thin": MU.SECTION_THIN_DB, "payoff": MU.SECTION_PAYOFF_DB}
    m = bed.mean(axis=1)
    assert lv(m, 21, 27) - lv(m, 10, 19) <= -4.5                         # thinner under the setback
    assert lv(m, 28.3, 30) - lv(m, 26, 27.7) >= 4.5                      # and back on the turn
    assert lv(m, 46, 56) - lv(m, 30, 44) >= 1.0                          # the payoff over the climb
    f = flat.mean(axis=1)
    assert abs(lv(f, 21, 27) - lv(f, 10, 19)) < 0.5                      # no sections: the seat as before
