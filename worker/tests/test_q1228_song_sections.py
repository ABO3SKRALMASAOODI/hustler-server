"""q1228 cause 1 (p6952, #3647, #3373): the shot changes of a song edit onto its verse changes.

The customer uploaded an 84 s song edit and asked twice for the shot changes to land on the changes of verse.
analyze_music answered "There is no music in this edit" (it read only a placed track), keep_segments merged the 11
touching spans the editor sent into one, and nothing moved.
"""
import json
import os
import sys
import wave

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agent_tools  # noqa: E402
import rhythm  # noqa: E402
from schemas import default_edl  # noqa: E402
from timeline import Timeline  # noqa: E402
from tools_ext import rhythm_tools  # noqa: E402
from test_q1221_beat_cuts_any_timeline import Ctx  # noqa: E402

SR = 22050
DUR = 48.0
SHOTS = [0.0, 3.1, 7.0, 11.5, 15.2, 19.4, 24.0, 28.6, 33.3, 38.0, 44.0]
PROXY = {"id": 3, "kind": "proxy", "storage_key": "proxies/6952/p.mp4", "sha256": None}


def _song(path):
    """Three 16 s sections at 120 BPM: A (no hats), B (other chord, hats), A."""
    beat = 0.5

    def sec(freqs, hat):
        t = np.arange(int(16 * SR)) / SR
        y = sum(0.15 * np.sin(2 * np.pi * f * t) for f in freqs)
        n = int(0.12 * SR)
        env = np.exp(-np.arange(n) / SR * 30)
        rng = np.random.default_rng(1)
        for k in range(32):
            i = int(k * beat * SR)
            y[i:i + n] += 0.8 * np.sin(2 * np.pi * 55 * np.arange(n) / SR) * env
            if hat:
                j = i + int(beat / 2 * SR)
                y[j:j + n // 3] += 0.3 * rng.standard_normal(n // 3) * env[:n // 3]
        return y

    y = np.concatenate([sec([220, 277, 330], False), sec([196, 247, 294, 392], True),
                        sec([220, 277, 330], False)])
    y = (y / np.abs(y).max() * 0.9 * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(y.tobytes())


class Db:
    def run(self, fn, *args):
        if fn is agent_tools.dbx.latest_asset:
            return dict(PROXY) if args[1] in ("proxy", "original") else None
        return None


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    if not __import__("shutil").which("ffmpeg"):
        pytest.skip("ffmpeg is needed to decode the song")
    path = tmp_path / "song.wav"
    _song(path)
    monkeypatch.setattr(rhythm, "cached", lambda *a, **k: None)
    monkeypatch.setattr(rhythm, "store", lambda *a, **k: True)
    monkeypatch.setattr(agent_tools, "_audio_from_clip",
                        lambda c, a: ({"storage_key": "music/6952/own.m4a", "duration_s": DUR}, "", None))
    e = default_edl(DUR)
    e["keep"] = [[0.0, DUR]]
    e.pop("music", None)
    c = Ctx(e, duration=DUR)
    c.db = Db()
    c.index["shots"] = [{"start": t} for t in SHOTS]
    c.proxy_path = lambda: str(path)
    return c


def test_analyze_music_reads_the_song_inside_the_upload(ctx):
    res = rhythm_tools.analyze_music(ctx)
    assert "no music in this edit" not in res.lower(), res
    assert "SECTION CHANGES" in res, res
    changes = rhythm_tools.section_changes(ctx._w2_rhythm["__main__"][0])
    assert any(abs(t - 16.0) < 0.6 for t in changes), changes
    assert any(abs(t - 32.0) < 0.6 for t in changes), changes


def test_one_call_lands_the_shot_changes_on_the_section_changes_song_unbroken(ctx):
    res = agent_tools.beat_align_cuts(ctx, source="sections")
    assert res.startswith("EDL v"), res
    edl = ctx._edl
    changes = rhythm_tools.section_changes(ctx._w2_rhythm["__main__"][0])
    tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
    cuts = [tl.src_to_out(s) for s in SHOTS[1:]]
    for t in changes:                                    # a shot change on every section change, within a frame
        assert min(abs(c - t) for c in cuts) <= 1 / 30.0, (t, cuts)
    assert abs(tl.out_duration - DUR) < 0.05             # the song's length: no footage dropped or repeated
    song = [m for m in edl["music"] if m["storage_key"] == "music/6952/own.m4a"]
    assert len(song) == 1 and song[0]["start"] == 0.0 and (song[0].get("offset_s") or 0) == 0.0
    assert song[0]["end"] >= DUR - 0.05 and not song[0].get("loop")          # plays unbroken from 0
    assert any(v["start"] <= 0 and v["end"] >= DUR and v["gain_db"] <= -59 for v in edl["volume"])
    assert all(0.75 <= sp["factor"] <= 1.33 for sp in edl["speed"])
    for t in changes:
        assert f"{t:.2f}s)" in res                       # the times are named for the reply
    assert len(ctx.written) == 1


def test_named_section_times_are_used(ctx):
    res = agent_tools.beat_align_cuts(ctx, at_s=[20.0])
    assert res.startswith("EDL v"), res
    edl = ctx._edl
    tl = Timeline(edl["keep"], [], edl.get("speed") or [])
    assert min(abs(tl.src_to_out(s) - 20.0) for s in SHOTS[1:]) <= 1 / 30.0


def test_touching_spans_the_editor_lists_stay_boundaries():
    spans = [[0.0, 5.6], [5.6, 11.6], [11.6, 19.23], [19.23, 30.07], [30.07, 40.23]]
    base, replays = agent_tools._plan_keep_repeats(spans)
    assert base == spans and replays == []
    # a near-touch closes onto the seam; a sliver too short to be a span joins its neighbour
    base, _ = agent_tools._plan_keep_repeats([[0.0, 5.0], [5.005, 8.0], [8.0, 8.02]])
    assert base == [[0.0, 5.0], [5.0, 8.02]]


def test_an_alternative_the_customer_never_wrote_does_not_close_the_ask(monkeypatch):
    """p6952 msg 189930: the ledger wrote an alternative the customer never gave; the check then took the
    reply's excuse as it and recorded "make them line up with verse changes" as done."""
    from types import SimpleNamespace as NS
    from score import asks
    edl = {"keep": [[0.0, 20.0]], "music": [], "overlays": [], "texts": [], "captions": []}

    def ask(said, otherwise):
        return {"said": said, "want": "w", "kind": "edit", "span": "whole", "cut": "none", "length": "none",
                "items": [], "how": "measure", "where": "whole film", "pass": "p", "otherwise": otherwise,
                "devices": []}
    answer = {"lang": "en", "asks": [
        ask("make them line up with verse changes",
            "Explain why the cuts cannot match verse changes and stop, keeping the current film on screen."),
        ask("real motion from the photos", "explain the limitation and stop")]}
    monkeypatch.setattr(asks, "_call", lambda *a, **k: (json.loads(json.dumps(answer)),
                                                          {"usd": 0.0, "s": 0.1, "model": "m"}))
    ctx = NS(latest_edl=lambda: {"version": 3, "json": edl}, index={}, duration=20.0)
    ledger = asks.build(ctx, "no like get the old clips back and make them line up with verse changes",
                        history=[{"role": "user", "content": "Real motion from the photos. If not, Explain the "
                                                              "limitation and stop."}])
    assert ledger["asks"][0]["otherwise"] == ""                      # never said: dropped
    assert ledger["asks"][1]["otherwise"] == "explain the limitation and stop"   # their words: kept
    monkeypatch.setattr(asks, "_call", lambda *a, **k: ({"unasked": [], "asks": [
        {"id": "a1", "fulfilled_by": [], "full_length": False, "seen": "no verse grid", "rests_on": ["numbers"],
         "state": "not_done", "said_why_not": True, "made_against": False, "line": "not lined up"}]},
        {"usd": 0.0, "s": 0.1, "model": "m"}))
    monkeypatch.setattr(asks, "facts", lambda *a, **k: {})
    monkeypatch.setattr(asks, "digest", lambda *a, **k: ("", {}))
    monkeypatch.setattr(asks, "spoken", lambda *a, **k: "")
    monkeypatch.setattr(asks, "pauses", lambda *a, **k: "")
    import required_broll
    monkeypatch.setattr(required_broll, "check", lambda *a, **k: {})
    from score import patch
    monkeypatch.setattr(patch, "_own_media", lambda *a, **k: [])
    one = dict(ledger, asks=ledger["asks"][:1])
    verdict = asks.check(ctx, one, "I could not find the verses.", edl)
    assert verdict["asks"][0]["state"] == "not_done"
