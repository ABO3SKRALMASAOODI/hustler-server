"""q1221 cause 3 (#904, p6881): the first cut drew its running captions over a
finished Arabic edit's own burned-in titles (collisions at 33.7 s and 47.6-49.4 s).
The type on the frames the film shows is read (lines by the index's detector,
added-vs-filmed by one model call), and the film's captions stand down there."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import own_text  # noqa: E402


def test_spans_cover_every_flagged_second_and_merge():
    assert own_text.spans_of([33.25, 34.25, 47.25, 48.25, 49.25], 52.0) == \
        [[32.25, 35.25], [46.25, 50.25]]
    assert own_text.spans_of([], 52.0) == []


class _Ctx:
    def __init__(self):
        self.edl = {"keep": [[0.0, 52.0]], "captions": {"mode": "from_transcript"},
                    "fx": [{"type": "broll", "start": 10.0, "end": 12.0}]}
        self.workdir = None

    def latest_edl(self):
        return {"json": self.edl}

    def proxy_path(self):
        return "/nonexistent.mp4"


def test_captions_stand_down_where_the_upload_prints_its_titles(monkeypatch):
    ctx = _Ctx()
    frames = [(t + 0.25, b"jpg", True) for t in range(52)]
    monkeypatch.setattr(own_text, "measure", lambda c, e: (frames, 52.0))
    monkeypatch.setattr(own_text, "read_added", lambda c, f, s=None: [33.25, 47.25, 48.25, 49.25])
    calls = []

    def run(c, steps, name, args, started):
        calls.append((name, args))
        c.edl["caption_mutes"] = args["spans"]
        return "EDL v4: captions muted"
    spans = own_text.stand_down(ctx, [], 0.0, run)
    assert spans == [[32.25, 34.25], [46.25, 50.25]]
    muted = ctx.edl["caption_mutes"]
    for t in (33.7, 47.6, 48.5, 49.4):
        assert any(a <= t <= b for a, b in muted), t
    assert calls and calls[0][0] == "set_caption_mutes"


def test_no_reader_or_no_titles_leaves_the_captions(monkeypatch):
    ctx = _Ctx()
    monkeypatch.setattr(own_text, "measure", lambda c, e: ([(1.25, b"x", True)], 52.0))
    monkeypatch.setattr(own_text, "read_added", lambda c, f, s=None: None)
    steps = []
    assert own_text.stand_down(ctx, steps, 0.0, lambda *a: "EDL") == []
    assert steps and steps[0]["ok"] is False
    monkeypatch.setattr(own_text, "read_added", lambda c, f, s=None: [])
    assert own_text.stand_down(ctx, [], 0.0, lambda *a: "EDL") == []
    assert "caption_mutes" not in ctx.edl


def test_frames_under_a_cutaway_are_not_read(monkeypatch, tmp_path):
    import subprocess
    seen = []

    def fake_run(cmd, **kw):
        seen.append(float(cmd[cmd.index("-ss") + 1]))
        open(cmd[-1], "wb").write(b"\xff\xd8\xff")
        return subprocess.CompletedProcess(cmd, 0)
    import spatial
    monkeypatch.setattr(own_text.subprocess, "run", fake_run)
    monkeypatch.setattr(spatial, "analyze_frame", lambda p: {"text": [[0, 0, 1, 0.1]]})
    ctx = _Ctx()
    ctx.workdir = str(tmp_path)
    frames, prog = own_text.measure(ctx, ctx.edl)
    assert prog == 52.0 and len(frames) == 50          # 52 samples less the two under the cutaway
    assert not any(10.0 <= t < 12.0 for t in seen)
    assert not list(tmp_path.iterdir())
