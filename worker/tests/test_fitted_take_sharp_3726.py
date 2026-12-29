"""29 Dec 2026 (p6957 #3726, #3728): a landscape take in 9:16, sharp on every track and on its subject.

The first cut fits a take whose crops roam past one 9:16 window whole on its blurred copy (pad_blur). Its spine
shots' crops were camera zooms on that canvas, so the renderer enlarged the small fitted copy 2.16x and those
pieces opened the film softer than the upload, while the overlay pieces cropped from the source beside them were
sharp. A spine shot on such a frame is now an overlay of the take cropped from its own pixels and scaled once,
and a window that moves keeps its move (source_pan). And the saliency focus of a crop is the median of its
shot's samples, so two samples on a neighbouring house no longer swing the last shot off the estate.
"""
import shutil
import subprocess

import numpy as np
import pytest

import renderer
import schemas
from score import lower, source_guard

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")

CROP = [0.34, 0.0, 0.6564, 1.0]          # a 9:16 window of a 16:9 source, as p6957's b01.s0


def test_a_spine_shot_on_a_fitted_take_is_cut_from_the_source():
    it = {"id": "b01.s0", "pic": "main", "src": [0.0, 1.93], "f": [0, 58], "crop": [CROP] * 58}
    ov = lower.take_piece(it, 0, 58, 30.0, "b01.s0")
    assert ov["asset_key"] == "main" and ov["fit"] == "cover" and ov["kind"] == "video"
    assert ov["source_crop"] == [0.34, 0.0, 0.6564, 1.0] and "source_pan" not in ov
    assert renderer.takes_tone(ov)                                    # it carries the take's own grade too
    schemas.OverlayItem(**ov)
    moving = [[CROP[0] + 0.002 * i, 0.0, CROP[2] + 0.002 * i, 1.0] for i in range(58)]
    ov = lower.take_piece(dict(it, crop=moving), 0, 58, 30.0, "b01.s0")
    pan = ov["source_pan"]
    assert pan[0][0] == 0.0 and pan[-1][0] == ov["duration_s"] and pan[-1][1] > pan[0][1]
    schemas.OverlayItem(**ov)
    push = [[CROP[0] + 0.004 * i, 0.0, CROP[2] - 0.004 * i, 1.0] for i in range(20)]
    assert lower.take_piece(dict(it, crop=push), 0, 20, 30.0, "b01.s0") is None     # a push stays the camera
    assert lower.take_piece(dict(it, crop=[[-0.2, 0, 0.3, 1.0]]), 0, 58, 30.0, "b01.s0") is None


def _laplacian_var(img):
    g = img.astype(np.float64).mean(axis=2)
    lap = g[1:-1, 1:-1] * 4 - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    return float(lap.var())


def _frame(path, t, w, h):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t}", "-i", str(path), "-frames:v", "1",
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True)
    return np.frombuffer(r.stdout, np.uint8).reshape(h, w, 3)


@needs_ffmpeg
def test_the_take_piece_is_as_sharp_as_the_upload_and_the_old_zoom_was_not(tmp_path):
    src = tmp_path / "take.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=3",
                    "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p", str(src)], check=True, capture_output=True)
    index = {"words": [], "sentences": [], "silences": [], "shots": [],
             "video": {"duration": 3.0, "width": 1280, "height": 720, "fps": 30.0, "has_audio": False}}
    frame = {"ratio": "9:16", "mode": "pad_blur"}
    piece = {"id": "tk.b01", "asset_key": "main", "kind": "video", "start": 0.0, "duration_s": 3.0,
             "fit": "cover", "source_start_s": 0.0, "source_crop": CROP}
    zoom = {"id": "z.b01", "start": 0.0, "end": 3.0, "strength": 2.16, "mode": "path", "ease": "linear",
            "path": [{"f": 0.0, "cx": 0.5, "cy": 0.5, "s": 2.16}, {"f": 1.0, "cx": 0.5, "cy": 0.5, "s": 2.16}]}
    outs = {}
    for name, edl in (("zoom", {"keep": [[0.0, 3.0]], "frame": frame, "effects": {"zooms": [zoom]}}),
                      ("piece", {"keep": [[0.0, 3.0]], "frame": frame, "overlays": [piece]}),
                      ("crop", {"keep": [[0.0, 3.0]], "frame": {"ratio": "9:16", "mode": "crop"}})):
        edl = schemas.validate_edl(edl, 3.0).model_dump()
        out = tmp_path / f"{name}.mp4"
        work = tmp_path / name
        work.mkdir()
        renderer.render_edl(edl, index, str(src), str(out), str(work), preview=False, suppress_outro=True,
                            asset_locals={"main": str(src)})
        outs[name] = out
    w, h = 1080, 1920
    probe = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                     "stream=width,height", "-of", "csv=p=0", str(outs["crop"])]).decode().strip()
    w, h = (int(v) for v in probe.split(","))
    sharp = {k: _laplacian_var(_frame(v, 1.5, w, h)) for k, v in outs.items()}
    assert sharp["piece"] > 0.85 * sharp["crop"], sharp           # as sharp as the upload's own pixels
    assert sharp["zoom"] < 0.6 * sharp["crop"], sharp             # the old canvas zoom: an enlarged small copy


@needs_ffmpeg
def test_a_moving_window_follows_its_keys(tmp_path):
    src = tmp_path / "take.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=2",
                    "-c:v", "libx264", "-crf", "14", "-pix_fmt", "yuv420p", str(src)], check=True, capture_output=True)
    index = {"words": [], "sentences": [], "silences": [], "shots": [],
             "video": {"duration": 2.0, "width": 640, "height": 360, "fps": 30.0, "has_audio": False}}
    w9 = 0.3164
    base = {"id": "tk.p", "asset_key": "main", "kind": "video", "start": 0.0, "duration_s": 2.0, "fit": "cover",
            "source_start_s": 0.0, "source_crop": [0.1, 0.0, 0.1 + w9, 1.0]}
    outs = {}
    for name, ov in (("pan", dict(base, source_pan=[[0.0, 0.1 + w9 / 2, 0.5], [2.0, 0.6 + w9 / 2, 0.5]])),
                     ("left", base), ("right", dict(base, source_crop=[0.6, 0.0, 0.6 + w9, 1.0]))):
        edl = schemas.validate_edl({"keep": [[0.0, 2.0]], "frame": {"ratio": "9:16", "mode": "pad_blur"},
                                    "overlays": [ov]}, 2.0).model_dump()
        out = tmp_path / f"{name}.mp4"
        (tmp_path / name).mkdir()
        renderer.render_edl(edl, index, str(src), str(out), str(tmp_path / name), preview=True, suppress_outro=True,
                            asset_locals={"main": str(src)})
        outs[name] = out
    probe = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                     "stream=width,height", "-of", "csv=p=0", str(outs["pan"])]).decode().strip()
    w, h = (int(v) for v in probe.split(","))

    def diff(a, b, t):
        return float(np.abs(_frame(outs[a], t, w, h).astype(int) - _frame(outs[b], t, w, h).astype(int)).mean())
    assert diff("pan", "left", 0.02) < diff("pan", "right", 0.02)      # it opens on the first key
    assert diff("pan", "right", 1.9) < diff("pan", "left", 1.9)        # and ends on the last


def test_two_samples_on_a_neighbour_do_not_swing_the_window():
    # p6957's b07.s1: samples every 0.5 s on the estate (0.53) but two on the house beside it (0.21)
    focus = {34.0: 0.53, 34.5: 0.53, 35.0: 0.53, 35.5: 0.21, 36.0: 0.22, 36.5: 0.53, 37.0: 0.53}
    perception = {"samples": [{"t": t, "focus": [x, 0.5]} for t, x in focus.items()]}
    index = {"_first_film_source_guard": True, "shots": [{"start": 0.0, "end": 37.4}],
             "video": {"width": 3840, "height": 2160, "duration": 37.4}}
    item = {"id": "b07.s1", "k": "shot", "pic": "main", "src": [35.0, 36.9], "f": [0, 57]}
    l1 = {"frame": [1080, 1920], "items": [item]}
    report = source_guard.apply(l1, index, perception)
    mids = [(c[0] + c[2]) / 2 for c in item["crop"]]
    assert report[0]["reason"] == "local_saliency_crop"
    assert min(mids) > 0.45, sorted(set(round(m, 3) for m in mids))
