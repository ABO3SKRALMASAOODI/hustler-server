"""P0 #2658 / #2662 / #1932 / #787 (7 Dec 2026): a Pro customer's final of a
74-clip film cut from 4K camera originals (p6604, job 144027) opened every
video decoder in one ffmpeg, needed ~17 GB, and was OOM-killed on the 12 GiB
batch lane twice; the export never landed. A final with many video reads now
renders its picture window by window (render_plan.bounded_windows,
renderer._bounded_main_program) with the audio rebuilt once."""
import shutil
import subprocess

import numpy as np
import pytest

import config
import media
import render_plan
import renderer
from schemas import validate_edl


def test_windows_bound_reads_and_never_cut_inside_a_graphic():
    # 74 back-to-back clips of ~6 s after 13 s of the main source, like p6604.
    reads, t = [], 13.06
    for i in range(74):
        d = 2.5 + (i % 5) * 1.7
        reads.append((round(t, 2), round(t + d, 2)))
        t += d
    blocked = [(40.0, 47.5), (100.2, 130.9)]
    windows = render_plan.bounded_windows(t, 25, reads, blocked, 8)
    assert windows[0][0] == 0.0 and abs(windows[-1][1] - t) < 0.04
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    for a, b in windows:
        n = sum(1 for ra, rb in reads if ra < b - .02 and rb > a + .02)
        assert n <= 8
        assert abs(a * 25 - round(a * 25)) < 1e-6
    cuts = [b for _a, b in windows[:-1]]
    assert not any(x + .02 < c < y - .02 for c in cuts for x, y in blocked)
    assert not any(x + .02 < c < y - .02 for c in cuts for x, y in reads)


def test_a_small_program_is_not_split():
    assert render_plan.bounded_windows(
        10, 30, [(1, 2), (3, 4)], [], 8) is None


def ff(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True,
                          capture_output=True, timeout=120).stdout


def gray(path, t):
    return np.frombuffer(ff("-ss", f"{t:.3f}", "-i", str(path), "-frames:v",
                            "1", "-vf", "format=gray", "-f", "rawvideo", "-"),
                         np.uint8).astype(float)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="FFmpeg and FFprobe required")
@pytest.mark.parametrize("outro", [False, True])
def test_bounded_final_matches_the_single_graph(tmp_path, monkeypatch, outro):
    source = tmp_path / "source.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=12", "-f", "lavfi",
       "-i", "sine=frequency=731:sample_rate=48000:duration=12",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac",
       str(source))
    clips = {}
    for n, pattern in enumerate(("mandelbrot", "rgbtestsrc", "smptebars")):
        clip = tmp_path / f"clip{n}.mp4"
        ff("-f", "lavfi", "-i", f"{pattern}=s=320x180:r=30", "-t", "6",
           "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", str(clip))
        clips[f"clip{n}.mp4"] = str(clip)
    monkeypatch.setattr(renderer, "_render_asset_source",
                        lambda key, *a, **k: clips.get(key, str(source)))
    if not outro:
        monkeypatch.setattr(renderer, "outro_seconds", lambda _p: 0.0)
    edl = validate_edl({
        "keep": [[0.0, 2.0], [4.0, 6.0]],
        "inserts": [dict(id=f"i{k}", kind="video", asset_key=f"clip{k % 3}.mp4",
                         at_output_s=2.0, duration_s=0.5 + 0.1 * (k % 3),
                         source_start_s=0.2 * k, mute=True)
                    for k in range(18)],
        "effects": {"fade_in_s": 0.4, "fade_out_s": 0.4},
    }, 12).model_dump()
    index = {"video": {"duration": 12}, "sentences": [], "words": []}

    seen = []
    real = render_plan.bounded_windows
    monkeypatch.setattr(render_plan, "bounded_windows",
                        lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    monkeypatch.setattr(config, "BOUNDED_MAIN_MAX_READS", 1000)
    single = tmp_path / "single.mp4"
    renderer.render_edl(edl, index, str(source), str(single),
                        str(tmp_path), False)
    assert not seen

    monkeypatch.setattr(config, "BOUNDED_MAIN_MAX_READS", 6)
    monkeypatch.setattr(config, "BOUNDED_MAIN_WINDOW_READS", 4)
    bounded = tmp_path / "bounded.mp4"
    got = renderer.render_edl(edl, index, str(source), str(bounded),
                              str(tmp_path), False)
    assert seen and seen[-1] and len(seen[-1]) >= 3

    want = media.duration_of(str(single))
    assert abs(got - want) <= 1.5 / 30
    assert abs(media.probe_audio_duration(str(bounded))
               - media.probe_audio_duration(str(single))) <= 0.05
    for t in np.linspace(0.1, want - 0.1, 14):
        assert np.abs(gray(bounded, t) - gray(single, t)).mean() < 6.0, t
