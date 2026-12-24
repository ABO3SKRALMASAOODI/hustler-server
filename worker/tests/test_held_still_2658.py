"""P0 #2658 (16 Dec 2026): finals of 13 4K clips were OOM-killed on the 12 GiB
slot and lost their effects (p6848, jobs 146085 and 146092). Two streams made
ffmpeg hold decoded 4K frames: a 51 s logo fed as a stream of its window's
length, and junctions drawn through one shared chain that reads the next clip
to its end."""
import re
import shutil
import subprocess

import numpy as np
import pytest

import config
import fxgraph
import renderer
from schemas import validate_edl

needs_ffmpeg = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="FFmpeg and FFprobe required")


def ff(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True,
                          capture_output=True, timeout=180).stdout


def frames(path):
    raw = ff("-i", str(path), "-vf", "scale=320:180:flags=area,format=gray", "-fps_mode",
             "passthrough", "-f", "rawvideo", "-")
    return np.frombuffer(raw, np.uint8).reshape(-1, 180, 320).astype(float)


@pytest.fixture
def media_files(tmp_path, monkeypatch):
    src, clip, logo = (str(tmp_path / n)
                       for n in ("source.mp4", "clip.mp4", "logo.png"))
    for path in (src, clip):
        ff("-f", "lavfi", "-i", "color=c=gray:s=320x180:r=60000/1001:d=9",
           "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=9",
           "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", path)
    ff("-f", "lavfi", "-i", "testsrc=s=160x90,format=rgba", "-frames:v", "1",
       logo)
    monkeypatch.setattr(
        renderer, "_render_asset_source",
        lambda key, *a, **k: logo if key.endswith(".png") else clip)
    monkeypatch.setattr(renderer, "outro_seconds", lambda _p: 0.0)
    return src


def graph_of(monkeypatch, render):
    seen = []
    real = renderer._render_media_run

    def spy(cmd, **kw):
        seen.append(" ".join(cmd))
        return real(cmd, **kw)
    monkeypatch.setattr(renderer, "_render_media_run", spy)
    render()
    return next(c for c in seen if "[vout]" in c)


INDEX = {"video": {"duration": 9}, "sentences": [], "words": []}


@needs_ffmpeg
@pytest.mark.parametrize("look", [
    dict(entrance="fade", exit="fade", transition_s=0.4, opacity=0.9),
    dict(entrance="fade", exit="fade", transition_s=0.5, rotation=12),
    dict(entrance="slide_left", exit="slide_up", transition_s=0.4),
    dict(entrance="fade"),
    dict(exit="fade", transition_s=0.37),
    dict(),
])
def test_a_held_still_shows_every_frame_of_the_looped_one(
        tmp_path, monkeypatch, media_files, look):
    edl = validate_edl({
        "keep": [[0.0, 8.0]],
        "overlays": [dict(id="o", kind="image", asset_key="logo.png",
                          start=0.53, duration_s=6.11, x=.6, y=.5, scale=.4,
                          **look)]}, 9).model_dump()

    def render(name):
        out = tmp_path / name
        renderer.render_edl(edl, INDEX, media_files, str(out), str(tmp_path),
                            False)
        return frames(out)
    held = render("held.mp4")
    monkeypatch.setattr(renderer, "HELD_STILL_MIN_S", 1e9)
    looped = render("looped.mp4")
    assert len(held) == len(looped)
    assert np.abs(looped[200] - looped[10]).mean() > 1, "no logo drawn"
    # The looped stream ran out two frames before its window did, so a still
    # with no fade out vanished early; held, it stays to its authored end.
    end = round(6.64 * 59.94)
    apart = np.abs(held - looped).mean(axis=(1, 2))
    assert max(apart[:end - 1].max(), apart[end + 1:].max()) < 0.25
    if not look.get("exit"):
        assert np.abs(held[end] - held[200]).mean() < 0.25


@needs_ffmpeg
def test_no_overlay_stream_lasts_as_long_as_its_window(
        tmp_path, monkeypatch, media_files):
    edl = validate_edl({
        "keep": [[0.0, 8.0]],
        "overlays": [dict(id="o", kind="image", asset_key="logo.png",
                          start=0.5, duration_s=7.0, scale=.4,
                          entrance="fade", exit="fade", transition_s=0.4)],
    }, 9).model_dump()
    graph = graph_of(monkeypatch, lambda: renderer.render_edl(
        edl, INDEX, media_files, str(tmp_path / "o.mp4"), str(tmp_path),
        False))
    for label in ("ovp0", "ovq0"):
        chain = next(p for p in graph.split(";") if p.endswith(f"[{label}]"))
        assert int(re.search(r"trim=end_frame=(\d+)", chain).group(1)) < 40
    assert "[ovp0]overlay" in graph and "eof_action=repeat" in graph


@needs_ffmpeg
@pytest.mark.parametrize("clip_s,shared", [(3.0, False), (0.8, True)])
def test_junctions_share_a_chain_only_between_short_shots(
        tmp_path, monkeypatch, media_files, clip_s, shared):
    n = 9
    edl = validate_edl({
        "keep": [[0.0, 2.0]],
        "inserts": [dict(id=f"i{k}", kind="video", asset_key="c.mp4",
                         at_output_s=2.0, duration_s=clip_s,
                         source_start_s=0.5 * k, mute=True)
                    for k in range(n)],
        "fx": [dict(id=f"j{k}", type="junction", stage="junction",
                    style="dissolve", duration_s=0.4,
                    at=round(2.0 + k * clip_s, 2)) for k in range(n)],
    }, 9).model_dump()
    rows = []
    token = fxgraph.collect(rows)
    try:
        graph = graph_of(monkeypatch, lambda: renderer.render_edl(
            edl, INDEX, media_files, str(tmp_path / "j.mp4"), str(tmp_path),
            False))
    finally:
        fxgraph.stop_collecting(token)
    assert all(r["rung"] == "full" for r in rows)
    assert (f"[jdx{n}A]" in graph) is shared


def test_a_film_that_lost_its_effects_is_drawn_again_on_the_lighter_graph():
    lost = {"devices": [{"id": "jn1", "rung": "omit", "graph_failed": True}],
            "rules": {}}
    assert not renderer.lost_effects_current(lost)
    # drawn by today's graph and lost again: served, not rendered forever
    assert renderer.lost_effects_current(
        {**lost, "rules": {"GRAPH_MEMORY_VERSION":
                           config.GRAPH_MEMORY_VERSION}})
    # an effect this lane cannot draw is not one the encoder lost
    assert renderer.lost_effects_current(
        {"devices": [{"id": "jn1", "rung": "omit"}]})
    assert renderer.lost_effects_current({})
