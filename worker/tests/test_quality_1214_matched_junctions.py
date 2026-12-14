"""p6732 / p6737 (14 Dec 2026): an open 'improve the transitions' became one
dissolve on every cut, which ghosted an anime edit's hard beat cuts. The
'matched' style gives each cut the device its measured energy calls for."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

import agent_tools  # noqa: E402
from tools_ext import punctuation_tools as P  # noqa: E402


class _TL:
    def __init__(self, end):
        self.out_duration = end

    def out_to_src(self, t):
        return t


def _choices(monkeypatch, cuts, end, beats, energy):
    monkeypatch.setattr(agent_tools, "_get_perception",
                        lambda _c: {"beats": beats, "energy": energy,
                                    "energy_bin_s": 0.5})
    every = [(c, None, None) for c in cuts]
    return P._energy_choices(object(), {}, _TL(end), every, every)


def test_beat_cuts_stay_hard_and_loud_beats_take_a_short_device(monkeypatch):
    # an anime edit: a cut on every beat (0.5 s), loud on every 4th beat
    cuts = [0.5 * i for i in range(1, 20)]
    energy = [1.0 if i % 4 == 0 else 0.2 for i in range(21)]
    got = _choices(monkeypatch, cuts, 10.0, cuts, energy)
    devices = {t: v for t, v in got.items() if v}
    assert not any(v[0] == "dissolve" for v in devices.values())
    assert 2 <= len(devices) <= 6                  # the loud beats only
    assert all(v[1] <= 0.2 for v in devices.values())
    spaced = sorted(devices)
    assert all(b - a >= 0.9 for a, b in zip(spaced, spaced[1:]))


def test_slow_shots_dissolve_and_middle_shots_whip(monkeypatch):
    cuts = [5.0, 10.0, 12.0, 14.0]
    got = _choices(monkeypatch, cuts, 20.0, [], [])
    assert got[5.0][0] == "dissolve" and got[5.0][1] <= 0.55
    assert got[12.0][0] in ("whip_up", "zoom_blur")
    assert got[12.0][1] <= 0.4 * 2.0 + 1e-9


def test_set_transitions_routes_matched_to_per_cut(monkeypatch):
    seen = {}
    monkeypatch.setattr(P, "set_junction",
                        lambda ctx, style, **kw: seen.update(style=style,
                                                             **kw) or "ok")
    assert agent_tools.set_transitions(object(), "matched") == "ok"
    assert seen["style"] == "matched"


def test_the_ledger_sees_what_the_film_is(tmp_path, monkeypatch):
    """The ledger reads the film's measured rhythm and its opening frames,
    not words alone (p6732: a countdown leader stayed as the opening)."""
    import shutil
    import subprocess

    import pytest
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg")
    from score import asks
    clip = tmp_path / "film.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=s=320x180:r=25:d=8", "-c:v", "libx264",
                    "-preset", "ultrafast", str(clip)], check=True)

    class _C:
        workdir = str(tmp_path)
        index = {"words": [{"w": "hi", "t0": 6.0, "t1": 6.3}],
                 "shots": [{"start": 0.0}, {"start": 4.0}]}

        def proxy_path(self):
            return str(clip)

    monkeypatch.setattr(agent_tools, "_get_perception",
                        lambda _c: {"beats": [4.0, 4.5], "bpm": 120})
    text, frames = asks.material(_C(), {"keep": [[0.0, 8.0]]})
    assert "1 cuts in 8.0 s" in text and "1 of 1 cuts land" in text
    assert "0 spoken words" in text
    assert len(frames) == 4 and all(os.path.exists(p) for _t, p in frames)
