"""A supplied picture that replaces the original fills the delivered frame
(9 Dec 2026, p5740: "EDIT VALENTINA ON VIDEO PLEASE PUTS THE HAIR DOWN
VERSION ON VIDEO AS REPLACED OF THE ORIGINAL").

The wave-4 branch film showed the 1392x736 photo as a small picture over a
blurred copy of itself in a 9:16 film (restyle_video's animated photograph
was CONTAINED), the editor then spliced the photo in as a 14.18 s insert, and
cut_output_range refused twice to cut the footage it no longer wanted. The
film shipped at 21.27 s with the original still on screen and the first
cut's title across her face.
"""
import subprocess
from types import SimpleNamespace as NS

import numpy as np
import pytest
from PIL import Image

import agent_tools
import db
import frame_fit
import keepout
import videorestyle
from schemas import default_edl, validate_edl

KEY = "images/1/valentina.jpeg"
WIDE = [0.17, 0.05, 0.88, 0.92]                       # the two people of p5740's photo
HEADS = [[0.2, 0.05, 0.6, 0.55], [0.69, 0.37, 0.88, 0.6]]


class _Ctx:
    """A 16:9 upload whose first cut is a 9:16 crop, with one supplied photo."""

    def __init__(self, tmp_path, duration=7.086, w=1280, h=720, frame=("9:16",)):
        self.project_id, self.workdir, self.duration = 1, str(tmp_path), duration
        self.has_main_video = True
        self.index = {"video": {"duration": duration, "width": w, "height": h, "fps": 30},
                      "words": [], "sentences": [], "shots": []}
        edl = default_edl(duration)
        if frame:
            edl["frame"] = {"ratio": frame[0], "mode": "crop"}
        self.edl = validate_edl(edl, duration).model_dump()
        self.writes = []
        self.asset = {"id": 9, "kind": "image_ref", "storage_key": KEY,
                      "meta": {"filename": "2779D27C_Original.jpeg"}}
        self.db = NS(run=self._run)
        self.user_message = "puts the hair down version on video as replaced of the original"

    def _run(self, fn, *args):
        import edit_batch
        if fn is edit_batch.project_media_keys:
            return {KEY}
        if fn is db.asset_by_key:
            return self.asset if args[1] == KEY else None
        return None

    def latest_edl(self):
        return {"version": len(self.writes) + 1, "json": self.edl}

    def write_edl(self, edl, desc):
        self.edl = validate_edl(edl, self.duration).model_dump()
        self.writes.append(desc)
        return f"EDL v{len(self.writes)} -> v{len(self.writes) + 1}: {desc}"


@pytest.fixture
def photo(tmp_path, monkeypatch):
    """A 1392x736 still: green field, a red 'figure' at x 0.17-0.6, blue at 0.69-0.88."""
    import shutil
    import storage
    img = np.zeros((736, 1392, 3), np.uint8)
    img[:, :] = (30, 200, 60)
    img[37:675, 237:835] = (230, 40, 40)
    img[272:675, 960:1225] = (40, 40, 230)
    path = tmp_path / "valentina.png"
    Image.fromarray(img).save(path)
    monkeypatch.setattr(storage, "download_to", lambda key, local: shutil.copy(str(path), local))
    monkeypatch.setattr(frame_fit, "picture_subject",
                        lambda p, faces=None: {"box": list(WIDE), "heads": [list(h) for h in HEADS]})
    from tools_ext import depth_tools
    monkeypatch.setattr(depth_tools, "_unavailable", lambda _: "")
    monkeypatch.setattr(videorestyle.config, "VIDEO_RESTYLE_MODEL", "")
    return path


def _titles_seen(monkeypatch):
    import motion_tools
    seen = []

    def keep_out(ctx, edl, a, b, why="the camera move"):
        seen.append((a, b, keepout.face_track(edl, ctx.index, *_size(ctx, edl), a, b)))
        return []
    monkeypatch.setattr(motion_tools, "keep_out_under_camera", keep_out)
    return seen


def _size(ctx, edl):
    from score import asks
    return asks.output_size(edl, ctx.index)


def test_the_photo_replacing_the_whole_film_fills_the_frame_it_sets(photo, tmp_path, monkeypatch):
    seen = _titles_seen(monkeypatch)
    ctx = _Ctx(tmp_path)
    res = videorestyle.restyle(ctx, "Valentina with her hair down", KEY, 0, 7.086)
    assert res.startswith("EDL v"), res
    edl = ctx.latest_edl()["json"]
    assert edl.get("frame") is None, "a wide subject no portrait crop holds: the film takes the upload's shape"
    fx, = edl["fx"]
    move = fx["move"]
    assert move["fit"] == "cover", "the photo fills the frame: no thumbnail over a blurred copy"
    assert (move["focus_x"], move["focus_y"]) == (pytest.approx(0.525), pytest.approx(0.485))
    assert fx["faces"] == HEADS and fx["picture_ar"] == pytest.approx(1392 / 736, abs=1e-3)
    assert "frame now follows the picture" in res and "filling the frame" in res
    assert edl["keep"] == [[0.0, pytest.approx(7.086, abs=0.01)]] and not edl.get("inserts"), "no time added"
    # the keep-out sees the photo's heads where the 16:9 frame shows them
    (a, b, track), = seen
    faces = [f for _t, fs in track for f in fs]
    assert faces and all(f[1] < 0.7 for f in faces)
    # placed once: a second call lays nothing new
    again = videorestyle.restyle(ctx, "Valentina with her hair down", KEY, 0, 7.086)
    assert "already covers" in again and len(ctx.latest_edl()["json"]["fx"]) == 1


def test_a_subject_the_frame_holds_keeps_the_frame_and_fills_it(photo, tmp_path, monkeypatch):
    _titles_seen(monkeypatch)
    monkeypatch.setattr(frame_fit, "picture_subject",
                        lambda p, faces=None: {"box": [0.6, 0.1, 0.8, 0.9], "heads": [[0.62, 0.1, 0.78, 0.4]]})
    ctx = _Ctx(tmp_path)
    videorestyle.restyle(ctx, "Valentina with her hair down", KEY, 0, 7.086)
    edl = ctx.latest_edl()["json"]
    assert edl["frame"]["ratio"] == "9:16"
    move = edl["fx"][0]["move"]
    assert move["fit"] == "cover" and move["focus_x"] == pytest.approx(0.7)
    # over part of the film the frame stays, and a subject it cannot hold is shown whole
    monkeypatch.setattr(frame_fit, "picture_subject",
                        lambda p, faces=None: {"box": list(WIDE), "heads": []})
    ctx = _Ctx(tmp_path / "b")
    videorestyle.restyle(ctx, "Valentina with her hair down", KEY, 1, 4)
    edl = ctx.latest_edl()["json"]
    assert edl["frame"]["ratio"] == "9:16" and edl["fx"][0]["move"]["fit"] == "contain"


def test_one_picture_per_window_between_restyle_and_add_overlay(photo, tmp_path, monkeypatch):
    _titles_seen(monkeypatch)
    ctx = _Ctx(tmp_path)
    res = agent_tools.add_overlay(ctx, KEY, 0, duration_s=7.09, fit="cover")
    assert res.startswith("EDL v"), res
    again = videorestyle.restyle(ctx, "Valentina with her hair down", KEY, 0, 7.086)
    assert "already replaces" in again and not ctx.latest_edl()["json"].get("fx")
    # the other order: the overlay takes the place of the camera move it would hide
    ctx = _Ctx(tmp_path / "b")
    videorestyle.restyle(ctx, "Valentina with her hair down", KEY, 0, 7.086)
    assert ctx.latest_edl()["json"]["fx"]
    res = agent_tools.add_overlay(ctx, KEY, 0, duration_s=7.09, fit="cover")
    assert res.startswith("EDL v") and "was removed, so the picture is laid once" in res
    edl = ctx.latest_edl()["json"]
    assert not edl.get("fx") and len(edl["overlays"]) == 1


def test_cutting_all_the_footage_behind_an_inserted_photo_replaces_its_picture(photo, tmp_path, monkeypatch):
    """The editor's route on the branch: insert the photo (the film doubles), then cut the
    footage's span. That was refused twice; the photo now takes the footage's place over its
    own sound, and the inserted time goes."""
    _titles_seen(monkeypatch)
    ctx = _Ctx(tmp_path)
    res = agent_tools.insert_media(ctx, KEY, 0, duration_s=7.09, fit="crop")
    assert res.startswith("EDL v"), res
    from timeline import Timeline
    edl = ctx.latest_edl()["json"]
    assert Timeline(edl["keep"], edl["inserts"], []).out_duration == pytest.approx(14.18, abs=0.02)
    res = agent_tools.cut_output_range(ctx, 7.09, 14.18)
    assert not res.startswith("REJECTED"), res
    edl = ctx.latest_edl()["json"]
    assert edl["keep"] == [[0.0, pytest.approx(7.086, abs=0.01)]] and not edl.get("inserts"), "the sound stays, the time goes"
    fx, = edl["fx"]
    assert (fx["start"], fx["end"]) == (0.0, pytest.approx(7.09, abs=0.01))
    assert fx["source"]["asset_key"] == KEY and fx["move"]["fit"] == "cover"
    assert "its PICTURE is replaced by the inserted still" in res
    # nothing at all left is still a true impossibility
    ctx = _Ctx(tmp_path / "b")
    assert agent_tools.cut_output_range(ctx, 0, 7.086).startswith("REJECTED")


def test_cutting_all_the_footage_behind_inserted_clips_leaves_the_clips():
    clip = "clips/1/rec.mov"
    edl = default_edl(10.0)
    edl["inserts"] = [{"id": "ins1", "asset_key": clip, "kind": "video", "at_output_s": 0.0,
                       "duration_s": 4.0}]

    class Ctx(_Ctx):
        def __init__(self):
            self.project_id, self.duration, self.has_main_video = 1, 10.0, True
            self.index = {"video": {"duration": 10.0, "width": 1920, "height": 1080, "fps": 30},
                          "words": [], "sentences": []}
            self.edl, self.writes = validate_edl(edl, 10.0).model_dump(), []
            self.db = NS(run=lambda fn, *a: {"id": 3, "kind": "video_clip", "storage_key": clip,
                                             "meta": {"width": 1920, "height": 1080}}
                         if fn is db.asset_by_key else None)
    ctx = Ctx()
    res = agent_tools.cut_output_range(ctx, 4.0, 14.0)
    assert res.startswith("EDL v"), res
    out = ctx.latest_edl()["json"]
    assert out["keep"] == [] and out["canvas"] and [i["id"] for i in out["inserts"]] == ["ins1"]


def test_the_keep_out_sees_the_faces_of_a_still_move():
    edl = validate_edl({"keep": [[0, 7.086]], "fx": [{
        "id": "ref_a", "type": "depth", "kind": "ken_burns", "start": 0, "end": 7.09, "stage": "screen",
        "source": {"kind": "asset", "asset_key": KEY}, "faces": HEADS, "picture_ar": 1392 / 736,
        "move": {"path": "push_in", "amount": 0.15, "focus_x": 0.525, "focus_y": 0.485}}]},
        7.1).model_dump()
    index = {"video": {"width": 1280, "height": 720, "duration": 7.086}, "shots": []}
    track = keepout.face_track(edl, index, 1280, 720, 0.5, 2.5)
    faces = [f for _t, fs in track for f in fs]
    assert faces
    wf = (1280 / 720) / (1392 / 736)
    left = 0.525 - wf / 2
    assert any(abs(f[0] - (0.2 - left) / wf) < 0.01 for f in faces)
    assert keepout._cover_windows(edl) == [(0.0, 7.09)]
    contained = dict(edl["fx"][0], move=dict(edl["fx"][0]["move"], fit="contain"))
    rect, *_ = keepout.picture_face_boxes(keepout._still_as_cover(contained, 720, 1280), 720, 1280)
    assert rect[1] > 0.2


def test_a_title_finding_moves_the_title_and_keeps_the_picture_filling(monkeypatch):
    """The check's 'a caption or title sits on her face' is not a crop to undo: the picture
    stays filling the frame, the titles move."""
    import motion_tools
    calls = []
    monkeypatch.setattr(motion_tools, "keep_out_under_camera",
                        lambda c, e, a, b, why="": calls.append((a, b)) or ["KEEP-OUT: 'mg1' moved"])

    class W:
        has_main_video, workdir = True, "/tmp"
        index = {"video": {"width": 1280, "height": 720, "duration": 7.086}}

        def __init__(self, edl):
            self.edl, self.written = edl, []

        def latest_edl(self):
            return {"version": 3, "json": self.edl}

        def write_edl(self, edl, desc):
            self.edl = validate_edl(edl, 7.1).model_dump()
            self.written.append(desc)
            return "EDL v4: " + desc
    fx = {"id": "ref_a", "type": "depth", "kind": "ken_burns", "start": 0, "end": 7.09, "stage": "screen",
          "source": {"kind": "asset", "asset_key": KEY},
          "move": {"path": "push_in", "amount": 0.15, "focus_x": 0.525, "focus_y": 0.485}}
    ctx = W(validate_edl({"keep": [[0, 7.086]], "fx": [fx]}, 7.1).model_dump())
    notes = frame_fit.repair_framing(ctx, [{"fix": "move_text", "at_s": 1.0, "what": "title on her face"}])
    assert notes == ["KEEP-OUT: 'mg1' moved"] and calls
    assert ctx.edl["fx"][0]["move"].get("fit") == "cover"


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="requires FFmpeg")
def test_the_delivered_film_shows_the_photo_filling_the_frame_over_the_original_sound(
        photo, tmp_path, monkeypatch):
    from audio_qc import _mono
    from w0b_probe import make_source
    from w1d_support import render
    _titles_seen(monkeypatch)
    ctx = _Ctx(tmp_path, duration=4, w=320, h=180)
    src = make_source(str(tmp_path / "source.mp4"), w=320, h=180, dur=4)
    ctx.proxy_path = lambda: src
    ctx.index["video"].update(fps=25, duration=4)
    baseline, out = str(tmp_path / "baseline.mp4"), str(tmp_path / "delivery.mp4")
    render(ctx.edl, src, baseline, idx=ctx.index, duration=4)
    videorestyle.restyle(ctx, "Valentina with her hair down", KEY, 0, 4)
    duration, report = render(ctx.edl, src, out, idx=ctx.index, duration=4, asset_locals={KEY: str(photo)})
    assert abs(duration - 4) < .06 and report[0]["rung"] == "full"
    assert np.corrcoef(_mono(baseline, 4), _mono(out, 4))[0, 1] > .999, "the original sound is kept"
    import json
    v = next(s for s in json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", out]))["streams"] if s["codec_type"] == "video")
    W, H = v["width"], v["height"]
    assert W > H, "the frame follows the landscape photo"
    for at in (0.2, 3.8):
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", str(at), "-i", out, "-frames:v", "1",
                                       "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
        f = np.frombuffer(raw, np.uint8).reshape(H, W, 3).astype(int)
        # the photo's green field reaches the frame's corners (no blurred bands), both figures show
        for x, y in ((0.03, 0.03), (0.97, 0.97), (0.03, 0.97)):
            r, g, b = f[int(H * y), int(W * x)]
            assert g > 150 and r < 110 and b < 110, (at, x, y, (r, g, b))
        assert f[int(H * 0.5), int(W * 0.3)][0] > 180, "the left figure (red) is in frame"
        assert f[int(H * 0.75), int(W * 0.84)][2] > 180, "the right figure (blue) is in frame"


def test_a_title_sized_for_the_frame_the_picture_replaced_may_be_resized():
    """The first cut's hook title was sized (1.3) for its 9:16 frame. When the supplied picture
    sets the film's 16:9 shape, the keep-out may size it for that frame (p5740: unshrunk it found
    no clear zone and stayed across her face); an editor's own size stays pinned otherwise."""
    import motion_templates
    import motion_tools
    item = {"template": "hook_title", "params": {"size": 1.3, "text": "Make a paper snowflake"}}
    spec = motion_templates.spec("hook_title")
    assert motion_tools._pinned_size(spec, item, NS()) == "size"
    assert motion_tools._pinned_size(spec, item, NS(frame_reshaped=True)) is None
