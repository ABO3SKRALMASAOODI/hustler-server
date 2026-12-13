"""p6768 (#904): the film's caption seat sat on the upload's own burned-in caption at 15.2 s. A chunk whose seat
the measured print covers moves to the nearest clear height; with none clear it stands on a pool."""
from types import SimpleNamespace

from score import compiler


def _ctx():
    return SimpleNamespace(shots=[], items=[], faces=None)


def test_caption_moves_off_measured_print(monkeypatch):
    monkeypatch.setattr(compiler, "mark_rects", lambda ctx, a, z: [[0.0, 0.586, 0.552, 0.711]])
    monkeypatch.setattr(compiler, "head_rects", lambda ctx, shot: [])
    ctx = _ctx()
    seat = compiler.off_print_seat(ctx, [0.5, 0.62], 0.5, 0.05, 0, 10)
    assert seat[1] != 0.62
    rect = [0.25, seat[1] - 0.025, 0.75, seat[1] + 0.025]
    assert not compiler.rects_touch(rect, [0.0, 0.586, 0.552, 0.711])
    assert ctx.cap_moved_off_print == 1


def test_caption_keeps_its_seat_when_nothing_is_printed_there(monkeypatch):
    monkeypatch.setattr(compiler, "mark_rects", lambda ctx, a, z: [[0.1, 0.05, 0.9, 0.12]])
    monkeypatch.setattr(compiler, "head_rects", lambda ctx, shot: [])
    assert compiler.off_print_seat(_ctx(), [0.5, 0.62], 0.5, 0.05, 0, 10) == [0.5, 0.62]


def test_print_everywhere_puts_the_line_on_a_pool(monkeypatch):
    monkeypatch.setattr(compiler, "mark_rects", lambda ctx, a, z: [[0.0, 0.0, 1.0, 1.0]])
    monkeypatch.setattr(compiler, "head_rects", lambda ctx, shot: [])
    chunk = {}
    assert compiler.off_print_seat(_ctx(), [0.5, 0.62], 0.5, 0.05, 0, 10, chunk) == [0.5, 0.62]
    assert chunk["_print_pool"] is True
