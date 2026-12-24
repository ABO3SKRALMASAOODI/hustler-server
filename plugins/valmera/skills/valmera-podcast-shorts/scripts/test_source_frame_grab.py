"""8 Dec m04: one 60 s frame grab at supply stopped a whole short; it ran fine on the next try."""
import subprocess

import wf1_source_frame as frames


def fake_run(outcomes, calls):
    def run(cmd, **kw):
        calls.append(kw.get("timeout"))
        out = outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return subprocess.CompletedProcess(cmd, 0, stdout=out)
    return run


def test_a_stalled_grab_is_tried_again_with_more_time(monkeypatch):
    calls = []
    stall = subprocess.TimeoutExpired("ffmpeg", 60)
    failed = subprocess.CalledProcessError(1, "ffmpeg")
    monkeypatch.setattr(frames.subprocess, "run", fake_run([stall, failed, b"PNG"], calls))
    assert frames.grab_png("ffmpeg", "src.mp4", 36.45) == b"PNG"
    assert calls == [60, 120, 240]


def test_samples_carry_on_past_a_grab_that_never_comes_back(tmp_path, monkeypatch):
    src = tmp_path / "source.mp4"
    src.write_bytes(b"x")
    calls = []
    stall = subprocess.TimeoutExpired("ffmpeg", 60)
    # 2 looks: the first look stalls on every try, the second comes back
    monkeypatch.setattr(frames.subprocess, "run", fake_run([stall, stall, stall, b"\x89PNG"], calls))
    out = frames.samples(str(src), [dict(start=0, end=8)], 8, tmp_path, "ffmpeg")
    assert [f["t"] for f in out] == [6.0]
    assert len(calls) == 4
