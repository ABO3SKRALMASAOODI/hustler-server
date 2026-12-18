"""A silence ask is pointed at measured dead air, never at a quiet-looking stretch the sound carries
(p5717, gate R3: the idle-stretch targets made the editor cut 16 s out of a music video)."""
import types

import agent_tools
import ask_targets


def _ctx(monkeypatch, gaps):
    monkeypatch.setattr(agent_tools, "_dead_air", lambda ctx, min_s: (gaps, "speech"))
    monkeypatch.setattr(agent_tools, "_read_liveness", lambda ctx, g, measure=True, within=None: None)
    return types.SimpleNamespace(has_main_video=True)


def test_a_silence_ask_whose_pauses_are_the_song_gets_no_cut_targets(monkeypatch):
    ask = {"id": "a1", "write_tool": "cut_silences", "kind": "edit"}
    assert ask_targets.lanes(ask) == ["dead_air"]
    ctx = _ctx(monkeypatch, [{"start": 36.3, "end": 38.8, "live": True, "why": "music plays"},
                             {"start": 49.8, "end": 55.3, "live": True, "why": "picture moves"}])
    note = ask_targets.note(ctx, ask, {"keep": [[0.0, 92.88]]}, track={"idle": [[36.0, 39.0, 0.1]]})
    assert "dead air in the film: none" in note.lower()
    assert "Idle stretches" not in note


def test_real_dead_air_is_the_silence_asks_target(monkeypatch):
    ask = {"id": "a1", "write_tool": "cut_silences", "kind": "edit"}
    ctx = _ctx(monkeypatch, [{"start": 10.0, "end": 12.5, "live": False},
                             {"start": 20.0, "end": 21.0, "live": True}])
    note = ask_targets.note(ctx, ask, {"keep": [[0.0, 30.0]]})
    assert "10-12.5 s" in note and "20-21 s" not in note
