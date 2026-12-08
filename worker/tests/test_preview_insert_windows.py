"""P0 #419 (7 Dec 2026): a preview decodes 4K b-roll at the preview's size.

p6604's 854x480 drafts opened 74 4K inserts inside one graph and took
1,000-3,057 s each with OOM kills. A large insert window is now pre-scaled
once, on its own, and the graph reads the small file; the window keeps the
authored source clock (re-timed onto the window file) and finals are
untouched.
"""
import os
import subprocess

import pytest

import media
import renderer


def _clip(path, w, h, seconds=4.0):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=30:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
         "-shortest", path], check=True)
    return path


@pytest.mark.parametrize("w,h,crop,expect", [
    (3840, 2160, None, True),
    (1920, 1080, None, True),
    (1280, 720, None, False),
    (3840, 2160, [0.0, 0.0, 0.2, 0.2], False),
    (0, 0, None, False),
])
def test_dims_only_when_the_source_is_much_bigger(w, h, crop, expect):
    item = {"kind": "video", "crop": crop}
    dims = renderer._preview_window_dims(item, {"width": w, "height": h},
                                         854, 480)
    assert bool(dims) is expect
    if dims:
        assert dims[0] % 2 == 0 and dims[1] % 2 == 0
        assert dims[0] >= 854 and dims[1] >= 480
        assert dims[0] < w


def test_anamorphic_source_keeps_its_original_read():
    assert renderer._preview_window_dims(
        {"kind": "video"}, {"width": 3840, "height": 2160, "sar": 1.333},
        854, 480) is None


def test_a_4k_insert_window_is_read_at_preview_size(monkeypatch, tmp_path):
    monkeypatch.setattr(renderer.config, "TMP_DIR", str(tmp_path))
    src = _clip(str(tmp_path / "broll.mp4"), 3840, 2160, 5.0)
    inserts = [
        {"id": "ins1", "kind": "video", "asset_key": "clips/1/a.mp4",
         "at_output_s": 0.0, "duration_s": 1.5, "source_start_s": 2.0},
        {"id": "ins2", "kind": "image", "asset_key": "images/1/b.png",
         "at_output_s": 1.5, "duration_s": 1.0},
    ]
    got = renderer._prescale_preview_inserts(
        inserts, lambda key, n: src, 854, 480)
    assert list(got) == [0]
    local, item = got[0]
    info = media.probe(local)
    assert info["height"] < 2160 and info["height"] >= 480
    assert info["has_audio"]
    # the window starts one second before the authored start
    assert item["source_start_s"] == pytest.approx(1.0, abs=0.01)
    assert info["duration"] >= item["source_start_s"] + 1.5 - 0.05
    assert inserts[0]["source_start_s"] == 2.0          # saved EDL untouched
    # the same window is served from the slot's cache the next time
    again = renderer._prescale_preview_inserts(
        inserts, lambda key, n: src, 854, 480)
    assert again[0][0] == local


def test_a_window_that_cannot_be_made_keeps_the_original(monkeypatch, tmp_path):
    monkeypatch.setattr(renderer.config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(renderer, "_render_probe",
                        lambda p: {"width": 3840, "height": 2160,
                                   "has_audio": False})
    inserts = [{"id": "ins1", "kind": "video", "asset_key": "clips/1/a.mp4",
                "at_output_s": 0.0, "duration_s": 1.0}]
    got = renderer._prescale_preview_inserts(
        inserts, lambda key, n: str(tmp_path / "missing.mp4"), 854, 480)
    assert got == {}


def _gray(path, t):
    import numpy as np
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path),
         "-frames:v", "1", "-vf", "scale=320:180,format=gray",
         "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    return np.frombuffer(raw, np.uint8).astype(float)


def test_preview_with_prescaled_window_matches_the_original_read(
        monkeypatch, tmp_path):
    import numpy as np
    from schemas import validate_edl
    main = _clip(str(tmp_path / "main.mp4"), 1280, 720, 10.0)
    broll = _clip(str(tmp_path / "broll.mp4"), 3840, 2160, 8.0)
    monkeypatch.setattr(renderer.config, "TMP_DIR", str(tmp_path / "tmp"))
    os.makedirs(tmp_path / "tmp")
    monkeypatch.setattr(
        renderer, "_render_asset_source",
        lambda key, *a, **k: broll if key.startswith("clips/") else main)
    monkeypatch.setattr(renderer, "outro_seconds", lambda *_a, **_k: 0.0)
    edl = validate_edl({"keep": [[0.0, 2.0], [2.0, 10.0]], "texts": [], "inserts": [
        {"id": "ins1", "kind": "video", "asset_key": "clips/1/a.mp4",
         "at_output_s": 2.0, "duration_s": 3.0, "source_start_s": 3.5}]},
        10.0).model_dump()
    index = {"video": {"duration": 10.0}, "sentences": [], "words": []}
    outs = {}
    for name, factor in (("windowed", 0.7), ("original", 0.0)):
        monkeypatch.setattr(renderer, "PREVIEW_WINDOW_MIN_FACTOR", factor)
        wd = tmp_path / name
        wd.mkdir()
        out = str(tmp_path / f"{name}.mp4")
        renderer.render_edl(edl, index, main, out, str(wd), True)
        outs[name] = out
    assert abs(media.duration_of(outs["windowed"])
               - media.duration_of(outs["original"])) < 0.1
    for at in (2.3, 3.5, 4.7, 6.0):
        a, b = _gray(outs["windowed"], at), _gray(outs["original"], at)
        assert a.size == b.size and a.size
        assert np.mean((a - b) ** 2) < 65, at
