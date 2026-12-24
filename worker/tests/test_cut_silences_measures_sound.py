"""cut_silences measures the sound before it calls a gap silent (p6906, #3532:
35 cuts placed from transcript gaps removed 24.2 s louder than -35 dB, part
of a girl's stage performance among it)."""
import os
import shutil
import subprocess
from copy import deepcopy

import pytest

import agent_tools
import cut_audio


def _w(word, t0, t1):
    return {"w": word, "t0": t0, "t1": t1}


class _Ctx:
    def __init__(self, words, duration, sound):
        self.duration = duration
        self.index = {"video": {"duration": duration, "fps": 25},
                      "words": words, "silences": [], "shots": []}
        self.edl = {"keep": [[0.0, duration]]}
        self.workdir = os.path.dirname(sound)
        self._sound = sound

    def latest_edl(self):
        return {"version": 1, "json": deepcopy(self.edl)}

    def write_edl(self, edl, description):
        self.edl = deepcopy(edl)
        return "EDL v2 " + description

    def cut_sound_source(self):
        return self._sound


def _sound(tmp_path):
    """12 s: speech-level tone 0-2 s, silence 2-4 s, a song (tone) 4-8 s,
    silence 8-10 s, speech 10-12 s."""
    path = str(tmp_path / "sound.wav")
    expr = ("0.3*sin(2*PI*440*t)*(lt(t,2)+gte(t,10))"
            "+0.2*sin(2*PI*660*t)*gte(t,4)*lt(t,8)")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{expr}':s=16000:d=12", path], check=True, capture_output=True)
    return path


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_quiet_parts_finds_only_the_quiet_runs(tmp_path):
    got = cut_audio.quiet_parts(_sound(tmp_path), [(2.1, 9.9)], 0.5)
    runs = got[(2.1, 9.9)]
    assert len(runs) == 2
    assert runs[0][0] == pytest.approx(2.1, abs=0.06) and runs[0][1] == pytest.approx(4.0, abs=0.06)
    assert runs[1][0] == pytest.approx(8.0, abs=0.06) and runs[1][1] == pytest.approx(9.9, abs=0.06)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_a_song_between_the_words_is_kept_its_silences_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_tools, "_read_liveness", lambda ctx, gaps, within=None: "unmeasured")
    words = [_w("hello", 0.2, 1.9), _w("thanks", 10.1, 11.8)]
    ctx = _Ctx(words, 12.0, _sound(tmp_path))
    out = agent_tools.cut_silences(ctx, min_silence_s=0.7, padding_s=0.12)
    keep = ctx.edl["keep"]
    kept = lambda t: any(a <= t < b for a, b in keep)
    assert all(kept(t) for t in (4.2, 5.5, 7.8)), keep      # the song stays
    assert not kept(3.0) and not kept(9.0), keep             # the silences go
    assert "MEASURED the sound" in out
