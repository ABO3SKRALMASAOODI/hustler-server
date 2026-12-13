"""p6786 (#3009): "export 60 fps 4K" got NO CHANGE (the export layer dropped fps) and the customer was told it is
impossible. The export now carries fps, the renderer makes the frames, and the tool says what it did."""
import json
import os
import shutil
import subprocess

import pytest

import renderer
import schemas


def test_the_export_layer_keeps_fps():
    assert schemas.export_input({"fps": 60, "resolution": "4k"}) == {"fps": 60.0}
    assert schemas.export_input({"fps": "60fps"}) == {"fps": 60.0}
    edl = schemas.EDL(keep=[[0.0, 5.0]], export={"fps": 60}).model_dump()
    assert edl["export"]["fps"] == 60.0
    assert schemas.EDL(keep=[[0.0, 5.0]], export={"fps": 240}).model_dump()["export"]["fps"] == 60.0


def test_an_export_written_before_fps_dumps_as_it_did():
    edl = schemas.EDL(keep=[[0.0, 5.0]], export={"max_size_mb": 100}).model_dump()
    assert "fps" not in edl["export"]
    assert "export" not in schemas.EDL(keep=[[0.0, 5.0]]).model_dump()


def test_the_rate_filter_makes_frames_for_a_slower_source():
    vf, how = renderer.frame_rate_filter(30.0, 60.0, 1080, 1920, 20.0)
    assert how == "interpolated" and "minterpolate=fps=60.000" in vf
    vf, how = renderer.frame_rate_filter(30.0, 60.0, 2160, 3840, 120.0)
    assert how == "blended" and vf.startswith("framerate=fps=60.000")
    assert renderer.frame_rate_filter(60.0, 30.0, 1080, 1920, 20.0)[1] == "decimated"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg on PATH")
def test_a_30_fps_render_is_delivered_at_60(tmp_path):
    src = str(tmp_path / "out.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x568:r=30:d=1.5",
                    "-f", "lavfi", "-i", "sine=d=1.5", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", src], check=True)
    got = renderer.conform_frame_rate({"export": {"fps": 60}}, src, str(tmp_path))
    assert got["to"] == 60.0 and got["how"] == "interpolated"
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", src],
                                      capture_output=True, text=True, check=True).stdout)
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert v["r_frame_rate"] in ("60/1", "60000/1000")
    assert any(s["codec_type"] == "audio" for s in probe["streams"])
    assert renderer.conform_frame_rate({"export": {"fps": 60}}, src, str(tmp_path)) is None
    assert not [f for f in os.listdir(tmp_path) if f.startswith("fps_")]


def test_the_editor_sets_60_fps_and_says_what_the_render_does(monkeypatch):
    import media
    from tests.test_export_size_target import Ctx, D
    ctx = Ctx({"keep": [[0.0, 20.0]], "export": {"max_size_mb": 4500.0}})
    ctx.proxy_path = lambda: "src.mp4"
    monkeypatch.setattr(media, "probe", lambda p: {"fps": 30.0})
    out = D.set_export_settings(ctx, fps=60)
    assert out.startswith("EDL v"), out
    assert ctx.edl["export"]["fps"] == 60.0 and ctx.edl["export"]["max_size_mb"] == 4500.0
    assert "60 fps" in out and "motion interpolation" in out


def test_the_batch_layer_keeps_fps():
    import copy
    import edit_batch
    before = schemas.validate_edl({"keep": [[0.0, 20.0]]}, 20.0).model_dump()
    after = edit_batch.apply_batch(copy.deepcopy(before),
                                   [{"action": "upsert", "layer": "export", "value": {"fps": 60}}], 20.0, [])
    edl = after if isinstance(after, dict) and "keep" in after else after[0]
    assert schemas.validate_edl(edl, 20.0).model_dump()["export"]["fps"] == 60.0
