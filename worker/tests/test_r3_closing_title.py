"""A keep write carries the film's last span through the upload's closing printed title (p5725, gate R3:
the editor's keep ended at 93.0 s and cut the end title that forms at 93.4 s)."""
import types

import agent_tools
import frame_fit


def _ctx(monkeypatch, holds, first=93.4):
    monkeypatch.setattr(frame_fit, "_samples", lambda ctx: [])
    monkeypatch.setattr(agent_tools, "title_holds", lambda samples, dur: holds)
    monkeypatch.setattr(agent_tools, "title_at", lambda path, end, hold: first)
    return types.SimpleNamespace(duration=98.0, proxy_path=lambda: "/nonexistent.mp4")


def test_the_closing_title_is_kept_long_enough_to_read(monkeypatch):
    ctx = _ctx(monkeypatch, [(91.5, 93.4, 98.0)])
    keep, note = agent_tools._keep_closing_title(ctx, [[0.0, 10.0], [90.0, 93.0]])
    assert keep[-1] == [90.0, 95.4] and "CLOSING TITLE KEPT" in note
    assert keep[0] == [0.0, 10.0]


def test_a_title_inside_the_film_is_left_to_the_editor(monkeypatch):
    ctx = _ctx(monkeypatch, [(7.0, 7.5, 9.0)], first=7.5)
    keep, note = agent_tools._keep_closing_title(ctx, [[0.0, 8.0], [20.0, 60.0]])
    assert keep == [[0.0, 8.0], [20.0, 60.0]] and note == ""
