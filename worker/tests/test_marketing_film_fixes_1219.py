"""Flaws in the delivered Marketing batch of 17 Dec 2026 (rating: .valmera/week-1120/delivery-ratings/marketing-1217),
fixed at their source in the music engine.

2. The bed was flat and everywhere: seat_programme_bed pushed every half second toward one target (the plan's 12 dB
   build kept at a quarter, clipped to 3 dB), and the Studio, where nobody speaks, sat as loud as under the speaker.
3. The Studio's typing, Send click and whoosh sat 13-25 dB under the bed: nothing measured them against it.
9. Film 04's music pick met one HTTP 503 and the cue was taken "by signal": the call was never asked again.
"""
import os
import sys
import urllib.error

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import music_film as MF  # noqa: E402
from score import music as MU  # noqa: E402

SR = MU.SR


def _db(x, a, b):
    seg = x[int(a * SR):int(b * SR)]
    return 10 * np.log10(max(float(np.mean(seg.astype(np.float64) ** 2)), 1e-12))


def _film():
    """Hook speech 0-3.4 s, the Studio 3.4-7.2 s (no voice), the export's speech 7.2-20 s; a bed that builds 12 dB
    over its first 8 s, then holds."""
    n = 22 * SR
    t = np.arange(n) / SR
    tone = np.sin(2 * np.pi * 220 * t).astype(np.float32)
    voice = np.zeros(n, np.float32)
    for a, b in ((0.0, 3.4), (7.2, 20.0)):
        voice[int(a * SR):int(b * SR)] = 0.1 * np.sin(2 * np.pi * 180 * t[int(a * SR):int(b * SR)])
    build = 10 ** (np.clip(t / 8.0, 0, 1) * 12.0 / 20) / 10 ** (12.0 / 20)
    music = (0.05 * tone * build).astype(np.float32)
    words = [(0.0, 3.4), (7.2, 20.0)]
    marks = dict(words=words, dur_s=22.0)
    plan = dict(end_hit_s=21.5, drop_at=7.0)
    return music, voice, marks, plan


def test_the_planned_build_reaches_the_mix():
    music, voice, marks, plan = _film()
    before = _db(music, 7.5, 8.0) - _db(music, 0.5, 1.0)
    MU.seat_programme_bed(music, voice, marks, plan, keep_shape=True, under_db=8.0)
    after = _db(music, 7.5, 8.0) - _db(music, 0.5, 1.0)
    assert abs(after - before) < 0.5                       # the build is whole (it was squashed to a quarter)
    # and the bed sits about under_db under the voice where he speaks
    assert 6.0 <= _db(voice, 10, 12) - _db(music, 10, 12) <= 10.0


def test_the_bed_rests_in_the_studio_and_comes_back_on_the_drop():
    music, voice, marks, plan = _film()
    MU.seat_programme_bed(music, voice, marks, plan, keep_shape=True, under_db=8.0)
    hook, under, studio = _db(music, 2.5, 3.0), _db(music, 9.0, 9.5), _db(music, 4.6, 6.4)
    laid = MU.rest_bed(music, marks["words"], marks["dur_s"], drop_at=plan["drop_at"])
    assert laid and laid[0][0] > 3.4 and laid[0][1] == 7.0            # after his last word, up again on the drop
    assert _db(music, 4.6, 6.4) <= studio - MU.REST_DB + 1.0           # the Studio rests
    assert abs(_db(music, 9.0, 9.5) - under) < 0.1                    # under his speech it is untouched
    assert abs(_db(music, 2.5, 3.0) - hook) < 0.1


def test_a_breath_between_words_is_not_a_rest():
    assert MU.rests([(0.0, 2.0), (2.6, 5.0)], 6.0) == []
    assert MU.rests([(0.0, 2.0), (1.5, 3.0), (6.0, 8.0)], 9.0) == [(3.25, 5.9)]


def test_the_studios_sounds_are_heard_over_the_bed():
    music, voice, marks, plan = _film()
    n = len(music)
    click = np.zeros(n, np.float32)
    at = int(5.0 * SR)
    click[at:at + int(0.05 * SR)] = 0.002                               # 13-25 dB under the bed, as delivered
    sounds = [dict(id="studio.snd0", s="click_1", start_s=5.0, db=-20.0, device="studio"),
              dict(id="reel.snd1", s="whoosh", start_s=9.0, db=-18.0)]

    def render(it):
        return click * (10 ** ((float(it["db"]) + 20.0) / 20))

    out = MU.hear_device_sounds(sounds, music, voice, render, 30.0)
    dev = out[0]
    lifted = render(dev)
    over = 10 * np.log10(np.mean(lifted[at:at + int(0.05 * SR)].astype(np.float64) ** 2)) - _db(music, 4.8, 5.2)
    assert over >= MU.DEVICE_OVER_BED_DB - 0.5
    assert dev["heard_over_bed_db"] >= MU.DEVICE_OVER_BED_DB - 0.5
    assert out[1] == sounds[1]                                           # the film's other sounds are as placed
    assert 20 * np.log10(np.abs(lifted).max()) <= MU.DEVICE_PEAK_DBFS + 0.01


def test_a_failed_music_pick_is_asked_again(monkeypatch):
    waits = []
    monkeypatch.setattr(MF, "_sleep", waits.append)
    answers = [urllib.error.HTTPError("u", 503, "Service Unavailable", {}, None), {"order": [2, 1], "why": "the build"}]

    def call(system, user, schema):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    pool = [dict(cid="a", title="A", about="x"), dict(cid="b", title="B", about="y")]
    got, why = MF.story_rank(dict(kind="marketing"), pool, call)
    assert got and got[0]["cid"] == "b" and why == "the build"
    assert waits == [MF.ASK_WAITS_S[0]]


def test_the_proxys_daily_cap_is_waited_out_and_a_spent_credit_is_final(monkeypatch):
    waits = []
    monkeypatch.setattr(MF, "_sleep", waits.append)
    capped = urllib.error.HTTPError("u", 503, "Service Unavailable", {}, None)
    capped.detail = "daily cap reached; resets 00:00 UTC"
    seq = [capped, {"ok": 1}]
    assert MF.ask_again(lambda *a: (lambda x: (_ for _ in ()).throw(x) if isinstance(x, Exception) else x)(seq.pop(0)), "s", "u", {}) == {"ok": 1}
    assert waits and waits[0] > 60
    spent = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
    spent.detail = '{"error": {"code": "insufficient_quota"}}'
    try:
        MF.ask_again(lambda *a: (_ for _ in ()).throw(spent), "s", "u", {})
        raise AssertionError("a spent credit is final")
    except urllib.error.HTTPError:
        pass
