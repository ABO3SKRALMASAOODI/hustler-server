"""Ticket #93 (p6895, 21 Dec 2026): a draft preview's sound correction cost about its encode again.

12.5 minutes of sound took 119-190 s, and p6777's 75-minute previews up to 35 minutes: every pass
used the slow AAC coder and carried the whole picture, and the same bytes were measured up to three
times. On the box image, the same input: 197 s before, 97 s after."""
import hashlib
import inspect
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import audio_qc  # noqa: E402
import mastering  # noqa: E402
import renderer  # noqa: E402
import true_peak  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not on PATH")
HOT = "0.98*sgn(sin(2*PI*330*t))*gt(mod(t,1.5),0.7)+0.3*sin(2*PI*90*t)"


def _film(path, seconds=8.0, sound=HOT):
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=160x90:r=24:d={seconds}"]
    if sound:
        cmd += ["-f", "lavfi", "-i", f"aevalsrc='{sound}|{sound}':s=48000:d={seconds}",
                "-c:a", "aac", "-b:a", "128k"]
    subprocess.run(cmd + ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
                   check=True, capture_output=True)


def _hash(path, stream):
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", stream, "-f", "md5", "-"],
                          check=True, capture_output=True).stdout


def _correct(path, workdir, coder):
    """The render job's own sequence on one file."""
    read = mastering.Readings()
    sound = true_peak.sound_alone(str(path), str(workdir))
    first = audio_qc.true_peak_of(read.text(sound))
    true_peak.guard(sound, bitrate="128k", workdir=str(workdir), measured=first,
                    meter=read.peak, coder=coder)
    report = mastering.guard(sound, str(workdir), bitrate="128k", read=read, coder=coder)
    text = read.text(sound)
    true_peak.join_sound(str(path), sound, str(workdir))
    return sound, report, text


@needs_ffmpeg
def test_the_corrected_sound_reaches_the_film_and_the_picture_is_untouched(tmp_path):
    film = tmp_path / "film.mp4"
    _film(film)
    picture = _hash(film, "0:v:0")
    assert mastering.measure(str(film))["tp"] > true_peak.CEILING_DBTP

    sound, report, text = _correct(film, tmp_path, true_peak.DRAFT_CODER)

    got = mastering.measure(str(film))
    assert got["tp"] <= true_peak.CEILING_DBTP and abs(got["i"] - mastering.TARGET) <= 1.0
    assert _hash(film, "0:v:0") == picture
    # What QC read is the sound that shipped, sample for sample.
    assert _hash(film, "0:a:0") == _hash(sound, "0:a:0")
    assert got == {k: pytest.approx(v) for k, v in zip(("i", "tp"), (report["i"], report["tp"]))}
    assert audio_qc.true_peak_of(text) == pytest.approx(got["tp"])
    assert abs(true_peak._duration(str(film)) - 8.0) < 0.1


@needs_ffmpeg
def test_no_pass_carries_the_picture_and_no_sound_is_measured_twice(tmp_path, monkeypatch):
    film = tmp_path / "film.mp4"
    _film(film)
    real, encodes, measured = subprocess.run, [], []

    def run(cmd, *a, **k):
        if "ebur128" in " ".join(map(str, cmd)):
            measured.append(hashlib.md5(open(cmd[cmd.index("-i") + 1], "rb").read()).hexdigest())
        elif cmd[0] == "ffmpeg" and "aac" in cmd:
            encodes.append(cmd)
        return real(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", run)
    _correct(film, tmp_path, true_peak.DRAFT_CODER)
    assert encodes and all(c[c.index("-aac_coder") + 1] == "fast" for c in encodes)
    assert not any(str(film) in c for c in encodes)
    assert len(measured) == len(set(measured))


@needs_ffmpeg
def test_a_film_without_sound_keeps_its_file(tmp_path):
    film = tmp_path / "mute.mp4"
    _film(film, sound=None)
    before = film.read_bytes()
    assert true_peak.sound_alone(str(film), str(tmp_path)) == str(film)
    true_peak.join_sound(str(film), str(film), str(tmp_path))
    assert film.read_bytes() == before and os.listdir(tmp_path) == ["mute.mp4"]


def test_an_export_keeps_the_default_coder():
    assert true_peak.coder_args(None) == []
    src = inspect.getsource(renderer._run_render_job)
    assert 'coder = true_peak.DRAFT_CODER if variant == "preview" else None' in src
