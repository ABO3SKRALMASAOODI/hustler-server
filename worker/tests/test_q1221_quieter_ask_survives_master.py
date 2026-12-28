"""q1221 cause 1 (#3387, p6886): "make the sound not too loud" took the music
from -4 to -10 dB and the social master re-normalised the music-only mix to
-14 LUFS, so drafts 48521 and 48523 both measured -14.1 LUFS. An asked gain
change on a mix with no voice now moves the master's target with it; the
whole film's master level can be lowered on purpose too."""
import json
import os
import re
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_tools  # noqa: E402
import renderer  # noqa: E402
from timeline import Timeline  # noqa: E402


class Ctx:
    def __init__(self, edl, words=()):
        self._edl = edl
        self.index = {"video": {"width": 1080, "height": 1920, "duration": 20.0},
                      "words": list(words)}
        self.written = []

    def latest_edl(self):
        return {"version": 1 + len(self.written), "json": self._edl}

    def write_edl(self, edl, desc):
        self._edl = edl
        self.written.append(desc)
        return f"EDL v1 -> v2: {desc}"


def _edl():
    return {"keep": [[0.0, 20.0]], "frame": {"ratio": "9:16"},
            "music": [{"id": "m1", "storage_key": "music/dark.mp3", "start": 0.0,
                       "end": 20.0, "gain_db": -4.0}]}


def _graph(edl):
    return renderer.build_filtergraph(
        edl, 20.0, True, Timeline(edl["keep"], []), None, [], {"words": []}, False,
        W=1080, H=1920, fps=30.0, src_w=1080, src_h=1920)


def _target(graph):
    return float(re.search(r"loudnorm=I=(-?[\d.]+)", graph).group(1))


@pytest.fixture(autouse=True)
def _names(monkeypatch):
    monkeypatch.setattr(agent_tools, "_track_name", lambda ctx, key: "Dark Cinematic")


def test_music_only_cut_moves_the_master():
    ctx = Ctx(_edl())
    before = _target(_graph(ctx._edl))
    res = agent_tools.set_audio_gain(ctx, "music", "m1", -10)
    assert res.startswith("EDL v"), res
    assert ctx._edl["master"]["level_db"] == -6.0
    after = _target(_graph(ctx._edl))
    assert before == -14.0 and after == -20.0
    assert "quieter" in res


def test_with_a_voice_the_master_holds_and_the_reply_says_how_to_lower_it():
    words = [{"w": "hello", "t0": 1.0 + k, "t1": 1.4 + k} for k in range(6)]
    ctx = Ctx(_edl(), words)
    res = agent_tools.set_audio_gain(ctx, "music", "m1", -10)
    assert not (ctx._edl.get("master") or {}).get("level_db")
    assert "level_db" in res


def test_whole_film_quieter_on_request():
    ctx = Ctx(_edl())
    res = agent_tools.set_master_loudness(ctx, True, level_db=-8)
    assert res.startswith("EDL v") and "-22 LUFS" in res
    assert _target(_graph(ctx._edl)) == -22.0


def _lufs(path):
    err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-af",
                          "ebur128=framelog=quiet", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", err)[-1])


def test_the_mastered_file_measures_quieter(tmp_path):
    """The renderer's own master chain on a music bed, before and after the
    ask: the second file measures at least 4 LU quieter."""
    ctx = Ctx(_edl())
    chain = lambda g: re.search(r"(loudnorm=I=[^,]+)", g).group(1)  # noqa: E731
    out = []
    for step in range(2):
        if step:
            agent_tools.set_audio_gain(ctx, "music", "m1", -10)
        g = _graph(ctx._edl)
        gain = ctx._edl["music"][0]["gain_db"]
        dst = str(tmp_path / f"m{step}.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "anoisesrc=d=12:c=pink:a=0.3", "-af",
                        f"volume={gain}dB,{chain(g)},aresample=48000", dst], check=True)
        out.append(_lufs(dst))
    assert out[0] - out[1] >= 4.0, out
