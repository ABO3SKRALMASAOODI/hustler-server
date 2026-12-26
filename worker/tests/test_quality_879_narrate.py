"""#879 (p6868, 17 Dec 2026): "add a female American voice-over" ended with the
Studio asking for a recording, because add_voiceover only lays an uploaded
file. narrate speaks the editor's script with the workflows' narrator (Phonon,
free, local) in a voice the user can name, and lays it like a voice-over."""
import numpy as np

import agent_tools
import narration


def test_voices_resolve_by_name_and_an_unknown_name_is_repaired():
    assert narration.resolve_voice("harper") == ("Harper", "")
    assert narration.resolve_voice(None) == ("Easton", "")
    voice, note = narration.resolve_voice("Siri")
    assert voice == "Easton" and "Harper (American female" in note
    assert "American female" in agent_tools.TOOLS["narrate"][1]


def test_the_script_is_spoken_line_by_line():
    assert narration.lines_of("Open the panel. Then click Save!\nDone") == \
        ["Open the panel.", "Then click Save!", "Done"]
    long = ", ".join(["a step that takes a while"] * 20)
    assert all(len(x) <= 221 for x in narration.lines_of(long))


def test_narrate_writes_an_asset_and_lays_it(monkeypatch, tmp_path):
    class Tts:
        sample_rate = 24000

        def synth(self, line, voice, seed):
            assert voice == "Harper"
            return np.zeros(int(0.1 * len(line) * 2400), np.float32) + 0.01
    monkeypatch.setitem(narration._TTS, "tts", Tts())
    put, rows, laid = {}, [], []
    monkeypatch.setattr(agent_tools.storage, "upload_file",
                        lambda path, key, ct: put.setdefault(key, path))
    monkeypatch.setattr(agent_tools, "add_voiceover",
                        lambda ctx, key, **kw: laid.append((key, kw)) or "EDL v2: voiceover")

    class Db:
        def run(self, fn, *a, **kw):
            rows.append((a, kw))
            return 1

    class Ctx:
        project_id = 9
        workdir = str(tmp_path)
        db = Db()
    res = agent_tools.narrate(Ctx(), "Hide the taskbar. Then open settings.",
                              voice="harper", start_output_s=1.5)
    assert res.startswith("EDL v2"), res
    assert "Harper reads 2 line(s)" in res and "1.50-" in res
    key = laid[0][0]
    assert key in put and laid[0][1]["start_output_s"] == 1.5
    assert rows[0][1]["meta"]["voice"] == "Harper"
    assert not list(tmp_path.iterdir())          # the work folder is deleted


def test_narrate_speaks_when_the_turns_workdir_is_gone(monkeypatch, tmp_path):
    """q1218 p6868: 31 of 35 narrate calls failed at once. A turn's workdir that no longer exists made mkdtemp raise
    outside narrate's own handler; the folder is made again and the narration is laid."""
    class Tts:
        sample_rate = 24000

        def synth(self, line, voice, seed):
            return np.zeros(2400, np.float32) + 0.01
    monkeypatch.setitem(narration._TTS, "tts", Tts())
    monkeypatch.setattr(agent_tools.storage, "upload_file", lambda path, key, ct: None)
    monkeypatch.setattr(agent_tools, "add_voiceover", lambda ctx, key, **kw: "EDL v2: voiceover")

    class Db:
        def run(self, fn, *a, **kw):
            return 1

    class Ctx:
        project_id = 9
        workdir = str(tmp_path / "gone" / "turn")
        db = Db()
    res = agent_tools.narrate(Ctx(), "Open the dashboard.")
    assert res.startswith("EDL v2"), res
