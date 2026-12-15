"""p6833 #2331: a cover given a size and a place fills that box, not the frame (15 Dec 2026)."""
import json
import shutil
import subprocess

import numpy as np
import pytest

from schemas import default_edl


def _ctx():
    from test_insert_fit import _Ctx
    ctx = _Ctx(default_edl(20), duration=20)
    ctx.index["video"].update(width=1920, height=1080)
    ctx.db.assets["clip"] = {"id": 9, "kind": "video_clip", "storage_key": "clip", "duration_s": 10,
                              "width": 1920, "height": 1080, "meta": {"filename": "tv.mp4"}}
    return ctx


def test_sized_cover_fills_its_box_and_says_so():
    import agent_tools
    ctx = _ctx()
    res = agent_tools.add_overlay(ctx, "clip", 1, duration_s=4, fit="cover", x=.6, y=.4, scale=.3)
    assert res.startswith("EDL v"), res
    ov = ctx.latest_edl()["json"]["overlays"][0]
    l, t, r, b = ov["box"]
    assert abs((r - l) - .3) < 1e-3 and abs((l + r) / 2 - .6) < 1e-3 and abs((t + b) / 2 - .4) < 1e-3
    assert abs((b - t) - .3) < 1e-3          # a 16:9 clip in a 16:9 frame: a box of the clip's own shape
    assert "FULL-FRAME" not in res and "fills that box" in res


def test_unsized_and_default_covers_stay_full_frame():
    import agent_tools
    ctx = _ctx()
    agent_tools.add_overlay(ctx, "clip", 1, duration_s=2, fit="cover")
    agent_tools.add_overlay(ctx, "clip", 5, duration_s=2, fit="cover", x=.5, y=.5, scale=.4)
    agent_tools.add_overlay(ctx, "clip", 9, duration_s=2, fit="cover", x=.5, y=.5, scale=1.0)
    assert all(not o.get("box") for o in ctx.latest_edl()["json"]["overlays"])


def test_explicit_box_and_move_overlay_resize():
    import agent_tools
    ctx = _ctx()
    agent_tools.add_overlay(ctx, "clip", 1, duration_s=4, fit="cover", box=[.7, .6, .2, .1])
    ov = ctx.latest_edl()["json"]["overlays"][0]
    assert ov["box"] == [.2, .1, .7, .6]     # corners in any order are put in order
    res = agent_tools.move_overlay(ctx, ov["id"], scale=.2, x=.3, y=.3)
    assert res.startswith("EDL v") and "box" in res, res
    l, t, r, b = ctx.latest_edl()["json"]["overlays"][0]["box"]
    assert abs((r - l) - .2) < 1e-3 and abs((l + r) / 2 - .3) < 1e-3
    agent_tools.move_overlay(ctx, ov["id"], scale=1.0)
    assert not ctx.latest_edl()["json"]["overlays"][0].get("box")


def test_batch_sized_cover_gets_its_box():
    import agent_tools
    ctx = _ctx()
    before = ctx.latest_edl()["json"]
    updated = json.loads(json.dumps(before))
    updated["overlays"] = [dict(id="ov1", asset_key="clip", kind="video", start=1, duration_s=3,
                                x=.25, y=.75, scale=.25, fit="cover")]
    notes = agent_tools._batch_fit_boxes(ctx, before, updated)
    assert updated["overlays"][0]["box"] and notes


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_render_draws_the_clip_inside_the_box(tmp_path):
    import renderer
    src, cover, out = [tmp_path / n for n in ("source.mp4", "cover.mp4", "out.mp4")]
    for path, colour in ((src, "red"), (cover, "blue")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={colour}:s=320x180:r=24:d=3",
                        "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", str(path)], check=True)
    edl = {"keep": [[0, 3]], "frame": {"ratio": "source"}, "overlays": [
        dict(id="tv", asset_key="cover", kind="video", start=0, duration_s=3, fit="cover",
             box=[.5, .5, .9, .9])]}
    index = {"video": {"duration": 3, "width": 320, "height": 180, "fps": 24, "has_audio": False},
             "words": [], "sentences": [], "silences": [], "shots": []}
    renderer.render_edl(edl, index, str(src), str(out), str(tmp_path), True,
                        suppress_outro=True, asset_locals={"cover": str(cover)})
    s = next(x for x in json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)]))["streams"] if x["codec_type"] == "video")
    w, h = s["width"], s["height"]
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(out), "-frames:v", "1",
                                   "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
    f = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 3).astype(int)
    inside, outside = f[int(h * .7), int(w * .7)], f[int(h * .2), int(w * .2)]
    assert inside[2] > 150 and inside[0] < 90, inside      # the clip, in its box
    assert outside[0] > 150 and outside[2] < 90, outside   # the footage around it
