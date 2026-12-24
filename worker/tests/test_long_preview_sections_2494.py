"""P0 #2494: job 146806 (p6906), a 61-minute draft of 338 pieces and 234
dissolves, was one graph of 6,876 filters on one thread: 36% after 49 minutes,
with the box idle and the agent's turns waiting on it. A long preview now
renders in sections of bounded size, transitions included, and its sound does
not hand every audio frame to every piece."""
import re
import subprocess
import threading
import time

import numpy as np
import pytest

import config
import fxgraph
import media
import render_plan
import renderer
from schemas import validate_edl


def ff(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True,
                          capture_output=True, timeout=180).stdout


def frames(path):
    raw = ff("-i", str(path), "-vf", "scale=160:90,format=gray", "-fps_mode",
             "passthrough", "-f", "rawvideo", "-")
    return np.frombuffer(raw, np.uint8).reshape(-1, 90, 160).astype(float)


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    path = tmp_path_factory.mktemp("src") / "source.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=30000/1001:d=40",
       "-f", "lavfi", "-i", "sine=frequency=731:sample_rate=48000:duration=40",
       "-vf", "geq=lum='lum(X,Y)*0.5+mod(N*53,120)':cb='cb(X,Y)':cr='cr(X,Y)'",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac",
       "-shortest", str(path))
    return path


def dissolved():
    """Off-grid cuts, some of them seamless joins, a dissolve on most."""
    keep = [[0.0, 3.17], [3.17, 6.41], [6.9, 10.03], [10.03, 13.3],
            [13.95, 17.22], [17.22, 20.51], [21.13, 24.4], [24.4, 27.77],
            [28.31, 31.6], [31.6, 34.93], [35.4, 39.7]]
    at, fx = 0.0, []
    for n, (a, b) in enumerate(keep[:-1]):
        at = round(at + b - a, 2)
        if n != 4:
            fx.append(dict(id=f"jn{n}", type="junction", stage="junction",
                           style="dissolve", at=at, duration_s=0.4))
    edl = validate_edl({"keep": keep, "fx": fx}, 39.9).model_dump()
    return edl, keep


def test_a_long_preview_with_dissolves_shows_the_single_graphs_frames(
        tmp_path, monkeypatch, source):
    edl, keep = dissolved()
    index = {"video": {"duration": 39.9}, "sentences": [], "words": []}
    single, split = tmp_path / "single.mp4", tmp_path / "split.mp4"
    renderer.render_edl(edl, index, str(source), str(single), str(tmp_path),
                        True)
    monkeypatch.setattr(config, "PARALLEL_FINAL_MIN_S", 10)
    monkeypatch.setattr(config, "PARALLEL_PREVIEW_MIN_S", 10)
    monkeypatch.setattr(config, "PARALLEL_WINDOW_PIECES", 3)
    seen, real = [], render_plan.parallel_windows
    monkeypatch.setattr(render_plan, "parallel_windows",
                        lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    drawn, told = [], []
    token = fxgraph.collect(drawn)
    try:
        renderer.render_edl(edl, index, str(source), str(split),
                            str(tmp_path), True, progress_cb=told.append)
    finally:
        fxgraph.stop_collecting(token)
    assert len(seen) == 1 and len(seen[0]) >= 3, seen
    rows = fxgraph.merge_report(drawn)
    assert {r["id"] for r in rows} == {i["id"] for i in edl["fx"]}
    assert {r["rung"] for r in rows} == {"full"}
    assert told == sorted(told) and told[-1] == 1.0
    a, b = frames(single), frames(split)
    assert abs(len(a) - len(b)) <= 1
    n = min(len(a), len(b), int(sum(e - s for s, e in keep) * 29.97) - 1)
    moved = np.where(np.abs(a[:n] - b[:n]).mean(axis=(1, 2)) >= 6.0)[0]
    assert not len(moved), (moved.tolist(), seen[0])
    assert abs(media.probe_audio_duration(str(split))
               - media.probe_audio_duration(str(single))) <= 0.05


@pytest.mark.parametrize("fx, windowed", [
    ([], True),
    ([dict(stage="junction", type="junction", style="dissolve")], True),
    ([dict(stage="junction", type="junction", style="datamosh")], False),
    ([dict(stage="world", type="grain", start=0, end=9)], False),
])
def test_only_effects_a_window_reproduces_are_windowed(fx, windowed):
    assert renderer._windowed_fx(fx) is windowed


def test_a_short_preview_keeps_its_single_graph(tmp_path, monkeypatch, source):
    edl, _keep = dissolved()
    index = {"video": {"duration": 39.9}, "sentences": [], "words": []}
    monkeypatch.setattr(render_plan, "parallel_windows",
                        lambda *a, **k: pytest.fail("windowed"))
    renderer.render_edl(edl, index, str(source), str(tmp_path / "o.mp4"),
                        str(tmp_path), True)


def test_a_drafts_sections_fit_its_slot(monkeypatch):
    import resource_usage
    monkeypatch.setattr(resource_usage, "snapshot", lambda: {
        "container_memory_limit_mib": 5120})
    assert renderer._parallel_sections(True) == 2
    token = renderer._PREVIEW_QUALITY.set("approval")
    try:
        assert renderer._parallel_sections(True) == 1
    finally:
        renderer._PREVIEW_QUALITY.reset(token)


def test_more_windows_than_workers_run_a_few_at_a_time():
    lock, live, peak = threading.Lock(), [0], [0]

    def task(n):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.03)
        with lock:
            live[0] -= 1
        return n
    got = renderer._render_at_once([lambda n=n: task(n) for n in range(9)],
                                   threading.Event(), lambda: None, workers=3)
    assert got == list(range(9)) and peak[0] <= 3


def test_a_woven_keep_can_be_split_from_its_sound():
    """The picture/sound split fell back on every film with junctions:
    'keep [fxv0][a_seg0] length unread'."""
    parts = []
    renderer._weave_windows(
        parts, [("v0", "a_seg0", 2.0), ("v1", "a_seg1", 1.5)], [60, 45],
        [(60, 6, "w0", 0)], 30)
    sound = [f"[0:a]atrim=start=0:end=2,aresample=48000,aformat=sample_fmts="
             f"fltp:channel_layouts=stereo[a_seg{n}]" for n in (0, 1)]
    picture = ["[0:v]split=3[v0][v1][w0]"]
    out = renderer._prune_graph_to_video(
        ";".join(picture + sound + parts + ["[vc]null[vout]",
                                            "[ac]anull[aout]"]), 30)
    assert "atrim=end_sample=96000" in out and "atrim=end_sample=72000" in out


def test_grouped_sound_taps_give_the_same_samples(tmp_path, source):
    n = 40
    spans = [(round(i * 0.97 + 0.013 * (i % 3), 3),
              round(i * 0.97 + 0.81, 3)) for i in range(n)]
    wide = ("[0:a]anull[asrc];[asrc]asplit=" + str(n + 1)
            + "".join(f"[ain{i}]" for i in range(n)) + "[rt];"
            + ";".join(f"[ain{i}]atrim=start={a}:end={b},asetpts=PTS-STARTPTS"
                       f"[s{i}]" for i, (a, b) in enumerate(spans))
            + ";[rt]volume=0.1[bed];" + "".join(f"[s{i}]" for i in range(n))
            + f"concat=n={n}:v=0:a=1[ac];"
            "[ac][bed]amix=inputs=2:duration=first[aout]")
    grouped = renderer._prune_graph_to_audio(wide)
    counts = [int(x) for x in re.findall(r"asplit=(\d+)", grouped)]
    assert max(counts) <= renderer.SOUND_TAPS_PER_SPLIT and len(counts) == 4

    def pcm(graph):
        return ff("-i", str(source), "-filter_complex", graph, "-map",
                  "[aout]", "-f", "s16le", "-")
    assert pcm(grouped) == pcm(wide)
