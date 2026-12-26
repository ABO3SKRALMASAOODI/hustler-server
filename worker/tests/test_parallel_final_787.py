"""P0 #787: a graded 549 s 4K final (job 144434) used 5 of the box's 8 cores,
because one ffmpeg runs its picture chain on one thread, and landed past its
20-minute deadline. A long, large final now renders a few picture sections at
once, cut on exact source frames, with the sound rebuilt whole."""
import subprocess
import threading

import numpy as np
import pytest

import config
import db as dbx
import media
import render_plan
import renderer
from schemas import validate_edl


def test_sections_are_even_and_avoid_graphics():
    windows = render_plan.parallel_windows(
        600, 30, 3, [(195, 205)], lambda f: f % 3 == 0)
    assert windows[0][0] == 0 and windows[-1][1] == 600
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    cuts = [a for a, _b in windows[1:]]
    assert len(cuts) == 2 and cuts[1] == 400
    assert cuts[0] in (195, 205)
    assert render_plan.parallel_windows(
        600, 30, 3, [(0, 600)], lambda f: True) is None
    assert render_plan.parallel_windows(600, 30, 1, [], lambda f: True) is None


def ff(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True,
                          capture_output=True, timeout=180).stdout


def frames(path):
    raw = ff("-i", str(path), "-vf", "scale=160:90,format=gray", "-fps_mode",
             "passthrough", "-f", "rawvideo", "-")
    return np.frombuffer(raw, np.uint8).reshape(-1, 90, 160).astype(float)


def film(tmp_path, rate):
    source = tmp_path / "source.mp4"
    # every frame differs from its neighbours by far more than the encoder
    ff("-f", "lavfi", "-i", f"testsrc2=s=320x180:r={rate}:d=40",
       "-f", "lavfi", "-i", "sine=frequency=731:sample_rate=48000:duration=40",
       "-vf", "geq=lum='lum(X,Y)*0.5+mod(N*53,120)':cb='cb(X,Y)':cr='cr(X,Y)'",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac",
       "-shortest", str(source))
    return source


EDITS = {
    "one clip": {"keep": [[0.0, 39.9]]},
    "cuts": {"keep": [[1.37, 13.11], [14.02, 26.83], [28.45, 39.21]],
             "texts": [dict(id="t1", text="Hello", start=11.0, end=13.0)],
             "effects": {"fade_in_s": 0.4, "fade_out_s": 0.4}},
}


@pytest.mark.parametrize("rate", ["30000/1001", "25"])
@pytest.mark.parametrize("cut", list(EDITS))
def test_sections_show_the_frames_the_single_graph_shows(
        tmp_path, monkeypatch, rate, cut):
    source = film(tmp_path, rate)
    edit = {**EDITS[cut], "effects": {
        "grade": "cinematic", "grade_custom": {"exposure": 0.2},
        **(EDITS[cut].get("effects") or {})}}
    edl = validate_edl(edit, 39.9).model_dump()
    index = {"video": {"duration": 39.9}, "sentences": [], "words": []}
    monkeypatch.setattr(config, "FINAL_LARGE_PIXELS", 320 * 180)
    single = tmp_path / "single.mp4"
    renderer.render_edl(edl, index, str(source), str(single), str(tmp_path),
                        False)
    monkeypatch.setattr(config, "PARALLEL_FINAL_MIN_S", 10)
    seen, real = [], render_plan.parallel_windows
    monkeypatch.setattr(render_plan, "parallel_windows",
                        lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    told = []
    split = tmp_path / "split.mp4"
    renderer.render_edl(edl, index, str(source), str(split), str(tmp_path),
                        False, progress_cb=told.append)
    assert len(seen) == 1 and len(seen[0]) == 3
    assert told == sorted(told) and told[-1] == 1.0
    a, b = frames(single), frames(split)
    # A part of a frame at an authored join or before the end card may round
    # the other way; inside a shot, where the sections are cut, none may.
    assert abs(len(a) - len(b)) <= 1
    fps = len(a) / media.duration_of(str(single))
    lengths = [e - s for s, e in edit["keep"]]
    joins = [sum(lengths[:n]) * fps for n in range(1, len(lengths))]
    shown = int(sum(lengths) * fps) - 1
    worst = np.abs(a[:shown] - b[:shown]).mean(axis=(1, 2))
    moved = np.where(worst >= 6.0)[0].tolist()
    assert all(any(abs(f - j) <= 1.5 for j in joins) for f in moved), (
        moved, joins, seen[0])
    assert len(moved) <= len(joins)
    assert abs(media.probe_audio_duration(str(split))
               - media.probe_audio_duration(str(single))) <= 0.05


def test_a_failed_section_still_delivers_the_film(tmp_path, monkeypatch):
    source = film(tmp_path, "25")
    edl = validate_edl({"keep": [[0.0, 39.9]]}, 39.9).model_dump()
    index = {"video": {"duration": 39.9}, "sentences": [], "words": []}
    monkeypatch.setattr(config, "FINAL_LARGE_PIXELS", 320 * 180)
    monkeypatch.setattr(config, "PARALLEL_FINAL_MIN_S", 10)
    real = renderer.render_edl

    def flaky(*args, **kwargs):
        if kwargs.get("render_fragment"):
            raise media.MediaError("section died")
        return real(*args, **kwargs)
    monkeypatch.setattr(renderer, "render_edl", flaky)
    out = tmp_path / "out.mp4"
    got = real(edl, index, str(source), str(out), str(tmp_path), False)
    assert abs(got - media.duration_of(str(out))) < 0.1 and got >= 39.8


def test_a_lost_lease_stops_every_section():
    stopped = threading.Event()

    def lost():
        raise dbx.JobLeaseLost("gone")
    with pytest.raises(dbx.JobLeaseLost):
        renderer._render_at_once([lost, lambda: stopped.wait(20)], stopped,
                                 lambda: None)
    assert stopped.is_set()


def test_memory_bounds_the_sections(monkeypatch):
    import resource_usage
    for limit, want in ((12288, 3), (8192, 2), (4096, 1), (None, 3)):
        monkeypatch.setattr(resource_usage, "snapshot", lambda limit=limit: {
            "container_memory_limit_mib": limit})
        assert renderer._parallel_sections() == want


@pytest.mark.parametrize("long_s, sections", [(30, 3), (300, None)])
def test_a_long_small_picture_renders_in_sections_too(
        tmp_path, monkeypatch, long_s, sections):
    """#780: job 146770, a 92-minute 1080p export of 139 plain cuts, ran at
    the speed of the film on one graph because only 1440p was split."""
    source = film(tmp_path, "30000/1001")
    keep = [[round(n * 1.3, 2), round(n * 1.3 + 1.21, 2)] for n in range(10)]
    keep += [[13.5, 26.0], [26.4, 39.7]]
    edl = validate_edl({"keep": keep, "export": {"max_size_mb": 4300}},
                       39.9).model_dump()
    index = {"video": {"duration": 39.9}, "sentences": [], "words": []}
    assert 320 * 180 < config.FINAL_LARGE_PIXELS
    monkeypatch.setattr(config, "PARALLEL_FINAL_MIN_S", 10)
    monkeypatch.setattr(config, "PARALLEL_FINAL_LONG_S", 10_000)
    single = tmp_path / "single.mp4"
    renderer.render_edl(edl, index, str(source), str(single), str(tmp_path),
                        False)
    monkeypatch.setattr(config, "PARALLEL_FINAL_LONG_S", long_s)
    seen, real = [], render_plan.parallel_windows
    monkeypatch.setattr(render_plan, "parallel_windows",
                        lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    split = tmp_path / "split.mp4"
    renderer.render_edl(edl, index, str(source), str(split), str(tmp_path),
                        False)
    if sections is None:
        assert not seen
        return
    assert len(seen) == 1 and len(seen[0]) >= 2
    a, b = frames(single), frames(split)
    assert abs(len(a) - len(b)) <= 1
    n = min(len(a), len(b))
    joins = np.cumsum([e - s for s, e in keep])[:-1] * 30000 / 1001
    moved = np.where(np.abs(a[:n] - b[:n]).mean(axis=(1, 2)) >= 6.0)[0]
    shown = int(sum(e - s for s, e in keep) * 30000 / 1001) - 1
    assert all(np.abs(joins - f).min() <= 1.5 for f in moved if f < shown), (
        moved, joins, seen[0])
    assert abs(media.probe_audio_duration(str(split))
               - media.probe_audio_duration(str(single))) <= 0.05
