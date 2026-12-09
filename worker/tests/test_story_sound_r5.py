"""A workflow film is never silent because its Director bound no accent (coherence round 5, 9 Dec 2026).

Round 4: the Walkman and Ghodsi 01 went out with no sound effects at all (sounds 0, 38 allowed; round 3 had two). The
story path's sound was the Director's bound accents alone (at most two): when the Director's model was unavailable,
gave a signal score, or no cue bound to a surviving picture, nothing sounded. The Director's accents now take their
place first and the film's own picture events (cards and photographs landing, the story's setback, turn and payoff)
are sounded around them by the screen placement every workflow film uses. Signal only: a synthetic narration, the
product's own library, no model."""
import json
import os
import shutil
import subprocess
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from score import sound as SD  # noqa: E402
from score import sound_screen as SCR  # noqa: E402

FF = os.environ.get("FFMPEG_BIN", "ffmpeg")
pytestmark = pytest.mark.skipif(shutil.which(FF) is None, reason="needs ffmpeg")
FPS = 30
DUR = 24.0


def _narration(path, dur, gaps):
    """A narrator: band-limited syllables at four a second, silent in the breaths named."""
    sr = 48000
    t = np.arange(int(dur * sr)) / sr
    rng = np.random.default_rng(11)
    n = rng.standard_normal(len(t)).astype(np.float32)
    sp = np.fft.rfft(n)
    hz = np.fft.rfftfreq(len(n), 1 / sr)
    sp[(hz < 200) | (hz > 3500)] = 0
    v = np.fft.irfft(sp, len(n)).astype(np.float32) * ((0.5 + 0.5 * np.sin(2 * np.pi * 4 * t)) ** 4).astype(np.float32)
    v = 0.25 * v / (np.abs(v).max() + 1e-9)
    for a, b in gaps:
        v[int(a * sr):int(b * sr)] = 0.0
    raw = path + ".f32"
    np.stack([v, v], 1).astype(np.float32).tofile(raw)
    subprocess.run([FF, "-v", "error", "-y", "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", raw, "-c:a", "pcm_s16le", path], check=True)
    os.remove(raw)


def _story(cues):
    """A narrated story reel's plan: a ground picture and a new photograph landing in its window every 1.5 s."""
    D = int(DUR * FPS)
    assets = {"g": {"kind": "image", "path": "ground.jpg", "w": 1080, "h": 1920}}
    items = [{"id": "g0", "k": "shot", "f": [0, D], "pic": "g"}]
    for k, f in enumerate(range(15, D - 30, 45)):
        assets[f"p{k:02d}"] = {"kind": "image", "path": f"p{k}.jpg", "w": 1600, "h": 1200}
        items.append({"id": f"c{k:02d}", "k": "card", "f": [f, f + 45], "pic": f"p{k:02d}", "x": 0.5, "y": 0.4, "w": 0.9, "h": 0.45})
    return {"l1": 1, "sid": "story", "seed": 3, "fps": FPS, "frame": [1080, 1920], "dur_f": D, "assets": assets,
            "spine": [{"f": [0, D], "src": [0.0, DUR]}], "voices": {}, "film": {}, "items": items, "sound": [],
            "picture_bound_sound": True, "story_cues": cues,
            "sound_beats": [{"f": 285, "role": "setback"}, {"f": 375, "role": "turn"}, {"f": 600, "role": "payoff"}]}


def _design(tmp_path, cues):
    src = str(tmp_path / "narration.wav")
    # the reel's cutter lands its pictures on the narrator's phrase ends: a breath before most landings
    gaps = [(f / FPS - 0.3, f / FPS + 0.05) for f in range(15, int(DUR * FPS) - 30, 45)][::1]
    _narration(src, DUR, gaps)
    words, t = [], 0.1
    while t < DUR - 0.6:
        if not any(a - 0.3 < t < b for a, b in gaps):
            words.append({"t0": round(t, 3), "t1": round(t + 0.22, 3)})
        t += 0.3
    return SD.design(_story(cues), index={"words": words, "video": {"duration": DUR}}, src=src, turn_s=20.0, bed=True,
                     supply={"np10": 6.5, "bed": True, "placement": "screen", "delivery_tail_s": 0.0})


def test_a_story_whose_director_bound_no_accent_still_sounds_its_pictures(tmp_path):
    sounds, rep = _design(tmp_path, [])
    assert "fault" not in rep, rep
    assert rep["placement"] == "director+picture" and rep["directed"]["sounds"] == 0
    hits = [s for s in sounds if s.get("layer") == "hit"]
    assert len(hits) >= 4, rep.get("dropped")                            # round 4: none at all
    landings = {it["f"][0] for it in _story([])["items"] if it["k"] == "card"}
    assert all(any(abs(s["event_f"] - f) <= 2 for f in landings) for s in hits)   # every sound answers a picture landing
    lib = SD.library()
    assert all(s["s"] in lib for s in sounds)
    allow = rep["allow"] + 3                                             # the hook, the turn and the close land beside the amount
    assert len({s["event_f"] for s in hits}) <= allow


def test_the_storys_setback_and_turn_land_with_an_accent(tmp_path):
    sounds, rep = _design(tmp_path, [])
    beats = {b["role"]: b for b in rep.get("story_beats") or []}
    assert {"setback", "turn"} <= set(beats), rep.get("story_beats")
    reach = SCR.TURN_REACH_S * FPS
    for role, mark in (("setback", 285), ("turn", 375)):
        assert abs(beats[role]["f"] - mark) <= reach
        assert any(abs(s["event_f"] - beats[role]["f"]) <= 2 for s in sounds), (role, [s["event_f"] for s in sounds])


def test_the_directors_bound_accent_stays_the_films_own_gesture(tmp_path):
    cue = {"f": 195, "beat": 2, "role": "contrast", "sound": "impact", "why": "the second photograph lands",
           "partner": {"after": "p04"}}
    sounds, rep = _design(tmp_path, [cue])
    directed = rep["directed"]
    if directed["sounds"]:                                               # the product library may lack the story master
        assert any(abs(s["event_f"] - 195) <= 2 for s in sounds)
        assert any(p.get("picture_event") for p in rep["placed"])
    assert len([s for s in sounds if s.get("layer") == "hit"]) >= 4
    json.dumps(rep, default=str)
