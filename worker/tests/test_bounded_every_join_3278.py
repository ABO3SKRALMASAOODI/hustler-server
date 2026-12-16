"""P0 #3278 / #780 (16 Dec 2026): a customer's final of 30 4K clips with a
dissolve on every join (p6839, job 146073) left the window planner no clip edge
to cut on, so the film rendered as one graph, the kernel killed it at 11.4 GB,
all 29 dissolves were dropped and the finished file was held from the customer.
A window may now open inside a clip, on exactly the next source frame."""
import shutil
import subprocess

import numpy as np
import pytest

import config
import fxgraph
import render_plan
import renderer
from schemas import validate_edl


def test_a_dissolve_on_every_join_still_renders_in_windows():
    durs = [12, 10, 9, 7, 7, 5, 5, 8, 8, 6, 5, 5.5, 5, 5, 3, 7, 7, 5, 4, 3.5,
            3.5, 7, 7, 6, 5, 7, 8, 8, 5]
    reads, t = [], 0.0
    for d in durs:
        reads.append((t, t + d))
        t += d
    wide = [(a - 1.0, a + 1.0) for a, _b in reads[1:]]
    tight = [(a - 0.5, a + 0.5) for a, _b in reads[1:]]
    assert render_plan.bounded_windows(t, 30, reads, wide, 8) is None
    inner = render_plan.inner_cut_spans(reads, tight, 30)
    windows = render_plan.bounded_windows(t, 30, reads, wide, 8, inner=inner)
    assert len(windows) >= 4
    assert windows[0][0] == 0.0 and abs(windows[-1][1] - t) < 0.04
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    for a, b in windows:
        assert sum(ra < b - .02 and rb > a + .02 for ra, rb in reads) <= 8
        assert not any(x + .02 < b < y - .02 for x, y in tight)


def test_free_clip_edges_are_preferred_to_a_cut_inside_a_clip():
    reads = [(float(i), float(i + 1)) for i in range(20)]
    plain = render_plan.bounded_windows(20, 30, reads, [], 8)
    assert render_plan.bounded_windows(
        20, 30, reads, [], 8,
        inner=render_plan.inner_cut_spans(reads, [], 30)) == plain


def ff(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True,
                          capture_output=True, timeout=180).stdout


def frames(path):
    raw = ff("-i", str(path), "-vf", "scale=80:44,format=gray", "-fps_mode",
             "passthrough", "-f", "rawvideo", "-")
    return np.frombuffer(raw, np.uint8).reshape(-1, 44, 80).astype(float)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="FFmpeg and FFprobe required")
@pytest.mark.parametrize("join", ["dissolve", "dip_black"])
@pytest.mark.parametrize("clip_fps", ["60000/1001", "30000/1001"])
def test_every_frame_matches_the_single_graph(tmp_path, monkeypatch, join,
                                              clip_fps):
    source = tmp_path / "source.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=12", "-f", "lavfi",
       "-i", "sine=frequency=731:sample_rate=48000:duration=12",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac",
       str(source))
    clips = {}
    # a bar crossing the picture: every source frame looks different
    for n, hue in enumerate((30, 150, 270)):
        clip = tmp_path / f"clip{n}.mp4"
        ff("-f", "lavfi", "-i", f"color=c=gray:s=320x180:r={clip_fps}:d=8",
           "-f", "lavfi", "-i", f"color=c=white:s=40x180:r={clip_fps}:d=8",
           "-filter_complex", f"[0][1]overlay=x='mod(n*8+{hue},320)':y=0",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-g",
           "15", str(clip))
        clips[f"clip{n}.mp4"] = str(clip)
    monkeypatch.setattr(renderer, "_render_asset_source",
                        lambda key, *a, **k: clips.get(key, str(source)))
    monkeypatch.setattr(renderer, "outro_seconds", lambda _p: 0.0)
    durs = [1.5 + 0.2 * (k % 3) for k in range(18)]
    program = {
        "keep": [[0.0, 2.0]],
        "inserts": [dict(id=f"i{k}", kind="video", asset_key=f"clip{k % 3}.mp4",
                         at_output_s=2.0, duration_s=d,
                         source_start_s=0.3 * (k % 10), mute=True)
                    for k, d in enumerate(durs)],
    }
    if join == "dissolve":
        at, program["fx"] = 2.0, []
        for k, d in enumerate(durs):
            program["fx"].append(dict(
                id=f"jn{k}", type="junction", stage="junction",
                style="dissolve", duration_s=0.4, at=round(at, 2)))
            at += d
    else:
        program["effects"] = {"transition": {
            "style": "dip_black", "duration_s": 0.3, "scope": "every_cut"}}
    edl = validate_edl(program, 12).model_dump()
    index = {"video": {"duration": 12}, "sentences": [], "words": []}

    monkeypatch.setattr(config, "BOUNDED_MAIN_MAX_READS", 1000)
    single = tmp_path / "single.mp4"
    renderer.render_edl(edl, index, str(source), str(single), str(tmp_path),
                        False)
    seen = []
    real = render_plan.bounded_windows
    monkeypatch.setattr(render_plan, "bounded_windows",
                        lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    monkeypatch.setattr(config, "BOUNDED_MAIN_MAX_READS", 6)
    monkeypatch.setattr(config, "BOUNDED_MAIN_WINDOW_READS", 5)
    bounded = tmp_path / "bounded.mp4"
    rows = []
    token = fxgraph.collect(rows)
    try:
        renderer.render_edl(edl, index, str(source), str(bounded),
                            str(tmp_path), False)
    finally:
        fxgraph.stop_collecting(token)
    devices = fxgraph.job_report(edl, rows)
    assert len(devices) == len(program.get("fx") or [])
    assert all(d["rung"] == "full" for d in devices), devices
    assert seen and seen[-1] and len(seen[-1]) >= 4
    one, many = frames(single), frames(bounded)
    assert len(one) == len(many)
    apart = np.abs(one - many).mean(axis=(1, 2))
    # the joins really are drawn: the plain cut shows something else there
    plain = tmp_path / "plain.mp4"
    bare = validate_edl({k: v for k, v in program.items()
                         if k not in ("fx", "effects")}, 12).model_dump()
    monkeypatch.setattr(config, "BOUNDED_MAIN_MAX_READS", 1000)
    renderer.render_edl(bare, index, str(source), str(plain), str(tmp_path),
                        False)
    drawn = np.abs(many - frames(plain)).mean(axis=(1, 2))
    at = 2.0
    for d in durs:
        k = int(round(at * 30))
        assert drawn[k - 3:k + 4].max() > 3, f"no join drawn at {at:.2f}"
        at += d
    cuts = {int(round(b * 30)) for _a, b in seen[-1][:-1]}
    # the frames either side of every cut are the single graph's own
    assert all(apart[c - 1:c + 2].max() < 3 for c in cuts)
    assert apart.max() < 3


def test_a_window_that_loses_an_effect_is_not_hidden_by_the_sound_pass():
    rows = []
    token = fxgraph.collect(rows)
    try:
        item = {"id": "jn1", "stage": "junction", "type": "junction"}
        fxgraph.report([fxgraph._row(item, "full", "sound pass")])
        fxgraph.report([fxgraph._row(item, "omit", "window 2")])
    finally:
        fxgraph.stop_collecting(token)
    assert fxgraph.merge_report(rows)[0]["rung"] == "omit"


def rgb(path, t):
    raw = ff("-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1", "-vf",
             "scale=320:180,format=rgb24", "-f", "rawvideo", "-")
    return np.frombuffer(raw, np.uint8).astype(float)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="FFmpeg and FFprobe required")
def test_windows_of_unlike_clips_join_into_one_steady_stream(
        tmp_path, monkeypatch):
    """The customer's film mixed full-range BT.601 phone clips with limited
    BT.709 drone clips. The join held one frame for 14.8 s."""
    def clip(name, rate, matrix, rng, hue):
        ff("-f", "lavfi", "-i", f"testsrc2=s=320x180:r={rate}:d=8",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=8", "-vf",
           f"hue=h={hue},scale=out_color_matrix={matrix}:out_range={rng},"
           f"format={'yuvj420p' if rng == 'pc' else 'yuv420p'}", "-shortest",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-g",
           "15", "-color_range", rng, "-colorspace", matrix, "-c:a", "aac",
           str(tmp_path / name))
        return str(tmp_path / name)
    clips = {"drone.mp4": clip("drone.mp4", "60000/1001", "bt709", "tv", 0),
             "phone.mp4": clip("phone.mp4", "30000/1001", "smpte170m", "pc",
                               90),
             "tall.mp4": clip("tall.mp4", "30", "smpte170m", "tv", 180)}
    source = clips["phone.mp4"]
    monkeypatch.setattr(renderer, "_render_asset_source",
                        lambda key, *a, **k: clips.get(key, source))
    monkeypatch.setattr(renderer, "outro_seconds", lambda _p: 0.0)
    # drone clips first, the phone's main footage in the middle, tall clips
    order = ["drone.mp4"] * 8 + ["phone.mp4"] * 5 + ["tall.mp4"] * 6
    edl = validate_edl({"keep": [[1.0, 3.0]], "inserts": [
        dict(id=f"i{k}", kind="video", asset_key=key, duration_s=1.5,
             at_output_s=0.0 if k < 8 else 2.0, source_start_s=0.25 * (k % 8),
             mute=True) for k, key in enumerate(order)],
        "fx": [dict(id=f"jn{k}", type="junction", stage="junction",
                    style="dissolve", duration_s=0.4, at=1.5 * (k + 1))
               for k in range(7)]}, 8).model_dump()
    index = {"video": {"duration": 8}, "sentences": [], "words": []}
    monkeypatch.setattr(config, "BOUNDED_MAIN_MAX_READS", 1000)
    single = tmp_path / "single.mp4"
    renderer.render_edl(edl, index, source, str(single), str(tmp_path), False)
    monkeypatch.setattr(config, "BOUNDED_MAIN_MAX_READS", 6)
    monkeypatch.setattr(config, "BOUNDED_MAIN_WINDOW_READS", 5)
    bounded = tmp_path / "bounded.mp4"
    renderer.render_edl(edl, index, source, str(bounded), str(tmp_path), False)

    tags = ff_probe(bounded, "frame=pix_fmt,color_range,color_space")
    assert len(set(tags)) == 1, set(tags)
    pts = sorted(float(x) for x in ff_probe(bounded, "packet=pts_time"))
    steps = np.diff(pts)
    assert steps.max() < 1.2 * np.median(steps)
    assert steps.min() > 0.8 * np.median(steps)
    assert len(pts) == len(ff_probe(single, "packet=pts_time"))
    for t in np.arange(0.75, 30.0, 1.5):
        # a 30 fps clip in a 29.97 film may repeat its frame one frame
        # apart from the single graph
        want = rgb(single, t)
        assert min(np.abs(rgb(bounded, t + k / 29.97) - want).mean()
                   for k in (-1, 0, 1)) < 5, t


def ff_probe(path, entries):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
         entries, "-of", "csv=p=0", str(path)], check=True,
        capture_output=True, text=True, timeout=120).stdout
    return [",".join(x.split(",")[:3]).strip(", ") for x in out.split("\n")
            if x.strip(", ")]
