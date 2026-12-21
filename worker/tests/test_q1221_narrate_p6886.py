"""q1221 cause 2 (#879, 5th recurrence, p6886): "put a voice over lay and a
music" ended with "I don't have a tool that can generate speech ... Upload a
recording". narrate is in the audio tools beside add_voiceover, tells the
editor to write the lines itself when the user gave none, and lays the
narration ducking the music under it like any voice."""
import numpy as np

import agent_tools
import narration


def test_narrate_sits_with_add_voiceover_and_says_it_writes_the_lines():
    audio = next(v for k, v in agent_tools.TOOL_DOMAINS.items() if "add_voiceover" in v)
    assert "narrate" in audio
    desc = agent_tools.TOOLS["narrate"][1]
    assert "write the lines yourself" in desc and "no recording" in desc


def test_the_narration_ducks_the_music(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "/Users/masaoodi/Documents/Valmera/audit/"
                       "subscriber-reliability-20260908/bin-arm:/usr/bin:/bin")

    class Tts:
        sample_rate = 24000

        def synth(self, line, voice, seed):
            return np.zeros(24000, np.float32) + 0.01
    monkeypatch.setitem(narration._TTS, "tts", Tts())
    monkeypatch.setattr(agent_tools.storage, "upload_file", lambda p, k, ct: None)
    laid = []
    monkeypatch.setattr(agent_tools, "add_voiceover",
                        lambda ctx, key, **kw: laid.append(kw) or "EDL v3: voiceover")

    class Ctx:
        project_id = 6886
        workdir = str(tmp_path)

        class db:
            @staticmethod
            def run(fn, *a, **kw):
                return 1
    res = agent_tools.narrate(Ctx(), "The regiment moves at dusk. The line holds.")
    assert res.startswith("EDL v3") and "Easton reads 2 line(s)" in res
    assert laid and laid[0]["duck_others"] is True
