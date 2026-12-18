"""The delivered frame keeps a picture's subject and the source's printed text
whole (wave-4 gate: p5740's supplied photo cropped through the head, p5590's
FAITHFULL card cut to "ITHFUL")."""
import json
import shutil
import subprocess
from types import SimpleNamespace as NS

import numpy as np
import pytest

import frame_fit
import keepout
from schemas import validate_edl


def _wide_photo(path, w=1392, h=736):
    """A wide still: red left third (the hair), green middle, blue right third."""
    import cv2
    img = np.zeros((h, w, 3), np.uint8)
    img[:, : w // 3] = (0, 0, 255)
    img[:, w // 3: 2 * w // 3] = (0, 255, 0)
    img[:, 2 * w // 3:] = (255, 0, 0)
    cv2.imwrite(str(path), img)
    return path


@pytest.fixture
def photo(tmp_path, monkeypatch):
    import storage
    src = _wide_photo(tmp_path / "valentina.jpg")
    monkeypatch.setattr(storage, "download_to",
                        lambda key, local: shutil.copy(str(src), local))
    return src


SUPPLIED = {"kind": "image_ref", "storage_key": "images/1/valentina.jpeg",
            "meta": {"filename": "2779D27C_Original.jpeg"}}
STOCK = {"kind": "image_ref", "storage_key": "stock/1/x.jpg",
         "meta": {"filename": "x.jpg", "stock": True}}


# ------------------------------------------------------------------ cover plan

def _subject(box, heads=None):
    return lambda path, faces=None: {"box": box, "heads": heads or [box]}


def test_a_supplied_wide_photo_fills_a_portrait_film_with_its_subject_whole(photo, tmp_path, monkeypatch):
    """9 Dec (p5740): a thumbnail over a blurred copy is not a replacement. A subject narrow
    enough for the 9:16 window fills the frame, the crop slid to hold all of it."""
    monkeypatch.setattr(frame_fit, "picture_subject", _subject([0.05, 0.1, 0.25, 0.9]))
    plan = frame_fit.cover_plan(NS(workdir=str(tmp_path)), SUPPLIED, [720, 1280], margin=1.04)
    assert not plan.get("fill") and not plan.get("frame")
    l, t, r, b = plan["source_crop"]
    assert l <= 0.05 and r >= 0.25 and abs((r - l) - (720 / 1280) / (1392 / 736)) < 1e-3
    assert plan["faces"] == [[0.05, 0.1, 0.25, 0.9]] and abs(plan["picture_ar"] - 1392 / 736) < 1e-3


def test_a_wide_subject_replacing_the_whole_film_sets_the_frame_to_the_picture(photo, tmp_path, monkeypatch):
    """p5740: Valentina and the child span x 0.17-0.88 of the 1392x736 photo. No 9:16, 4:5 or 1:1
    crop holds them; the photo replaces the whole film, so the film takes the upload's 16:9 shape
    and the photo fills it. Over part of the film the frame stays and the photo is shown whole."""
    monkeypatch.setattr(frame_fit, "picture_subject", _subject([0.17, 0.05, 0.88, 0.92]))
    plan = frame_fit.cover_plan(NS(workdir=str(tmp_path)), SUPPLIED, [720, 1280], margin=1.04,
                                whole=True, source_ar=16 / 9)
    assert plan["frame"] == "source" and not plan.get("fill")
    l, _t, r, _b = plan["source_crop"]
    assert l <= 0.17 and r >= 0.88
    assert "frame now follows the picture" in plan["note"]
    plan = frame_fit.cover_plan(NS(workdir=str(tmp_path / "b")), SUPPLIED, [720, 1280], margin=1.04,
                                whole=False, source_ar=16 / 9)
    assert plan["fill"] == "contain" and not plan.get("frame")
    # a subject the square holds: the nearest shape to the portrait one that holds it
    monkeypatch.setattr(frame_fit, "picture_subject", _subject([0.2, 0.05, 0.68, 0.95]))
    plan = frame_fit.cover_plan(NS(workdir=str(tmp_path / "c")), SUPPLIED, [720, 1280],
                                whole=True, source_ar=16 / 9)
    assert plan["frame"] == "1:1"


def test_the_subject_is_the_segmented_people_with_their_heads(tmp_path, monkeypatch):
    """Face detection reads a cartoon's hair as a face and misses the drawn faces; the person
    segmenter finds the people, hair included. Their union is the subject, the top of each
    silhouette a head."""
    import cv2
    import personseg
    path = tmp_path / "still.png"
    cv2.imwrite(str(path), np.zeros((100, 200, 3), np.uint8))
    prob = np.zeros((100, 200), np.float32)
    prob[5:95, 30:90] = 1.0          # a tall figure, hair to the waist
    prob[40:90, 140:170] = 1.0       # a small child
    prob[2:4, 190:192] = 1.0         # a speck, not a person
    monkeypatch.setattr(personseg, "available", lambda: True)
    monkeypatch.setattr(personseg, "segment", lambda img, cv: cv2.resize(prob, (320, 320)))
    got = frame_fit.picture_subject(path, faces=[])
    l, t, r, b = got["box"]
    assert abs(l - 0.15) < 0.02 and abs(r - 0.85) < 0.02 and abs(t - 0.05) < 0.02 and abs(b - 0.95) < 0.02
    assert len(got["heads"]) == 2
    tall = got["heads"][0]
    assert tall[1] < 0.06 and tall[3] < 0.95, "the head is the top of the figure"


def test_no_crop_holds_everyone_so_the_frame_fills_with_the_main_person_head_and_hair_whole(
        photo, tmp_path, monkeypatch):
    """Round 3 (p5740): Valentina (the largest person, x 0.17-0.61, her head and hair x 0.23-0.55)
    and the child across the table (x 0.69-0.88) do not fit one 9:16 crop of the 1392x736 photo.
    The film was a 16:9 band over a blur; the crop centred on her head fills the frame instead,
    whether the photo replaces all of the film or part of it."""
    head = [0.2284, 0.0476, 0.546, 0.5543]             # measured on the photo (u2net_human_seg)
    monkeypatch.setattr(frame_fit, "picture_subject", lambda path, faces=None: {
        "box": [0.1667, 0.0476, 0.8836, 0.9171], "heads": [head, [0.6861, 0.3682, 0.8836, 0.7038]],
        "main": {"box": [0.1667, 0.0476, 0.6128, 0.9171], "head": head}})
    for whole in (True, False):
        plan = frame_fit.cover_plan(NS(workdir=str(tmp_path / str(whole))), SUPPLIED, [720, 1280],
                                    margin=1.04, whole=whole, source_ar=16 / 9)
        assert not plan.get("fill") and not plan.get("frame"), plan
        l, t, r, b = plan["source_crop"]
        assert (t, b) == (0.0, 1.0) and abs((r - l) - (720 / 1280) / (1392 / 736)) < 1e-3
        mid = (head[0] + head[2]) / 2
        assert abs((l + r) / 2 - mid) < 1e-3, "centred on her head"
        assert min(r, head[2]) - max(l, head[0]) >= 0.85 * (head[2] - head[0])
        assert abs(plan["focus"][0] - mid) < 1e-3 and plan["margin"] == 1.0
        assert "main person" in plan["note"]


def test_the_main_person_is_the_largest_one_segmented(tmp_path, monkeypatch):
    import cv2
    import personseg
    path = tmp_path / "still.png"
    cv2.imwrite(str(path), np.zeros((100, 200, 3), np.uint8))
    prob = np.zeros((100, 200), np.float32)
    prob[5:95, 30:90] = 1.0
    prob[40:90, 140:170] = 1.0
    monkeypatch.setattr(personseg, "available", lambda: True)
    monkeypatch.setattr(personseg, "segment", lambda img, cv: cv2.resize(prob, (320, 320)))
    got = frame_fit.picture_subject(path, faces=[])
    l, t, r, b = got["main"]["box"]
    assert abs(l - 0.15) < 0.02 and abs(r - 0.45) < 0.02
    assert got["main"]["head"] == got["heads"][0]
    # one person: the subject is that person, no separate main
    prob[40:90, 140:170] = 0.0
    assert "main" not in frame_fit.picture_subject(path, faces=[])


def test_a_found_picture_slides_to_its_heads_or_is_shown_whole_when_they_do_not_fit(photo, tmp_path, monkeypatch):
    ctx = NS(workdir=str(tmp_path))
    monkeypatch.setattr(frame_fit, "picture_faces", lambda path: [[0.05, 0.2, 0.15, 0.5]])
    plan = frame_fit.cover_plan(ctx, STOCK, [720, 1280])
    assert plan.get("fill") is None and plan["source_crop"][0] == 0.0     # slid to the left head
    monkeypatch.setattr(frame_fit, "picture_faces",
                        lambda path: [[0.05, 0.2, 0.15, 0.5], [0.8, 0.2, 0.9, 0.5]])
    plan = frame_fit.cover_plan(NS(workdir=str(tmp_path / "b")), STOCK, [720, 1280])
    assert plan["fill"] == "contain"                                      # two heads, one narrow crop
    monkeypatch.setattr(frame_fit, "picture_faces", lambda path: [])
    plan = frame_fit.cover_plan(NS(workdir=str(tmp_path / "c")), STOCK, [720, 1280])
    assert not plan.get("fill") and not plan.get("source_crop")          # nothing measured: as before


def test_add_overlay_fills_the_film_with_the_whole_supplied_photo_and_moves_the_title_off_its_face(
        photo, monkeypatch):
    import agent_tools
    import motion_tools
    from schemas import default_edl
    from test_insert_fit import _Ctx
    heads = [[0.2, 0.05, 0.6, 0.55], [0.69, 0.37, 0.88, 0.6]]
    monkeypatch.setattr(frame_fit, "picture_subject", _subject([0.17, 0.05, 0.88, 0.92], heads))
    edl = default_edl(7.086)
    edl["frame"] = {"ratio": "9:16", "mode": "crop", "focus_x": 0.53}
    ctx = _Ctx(edl, duration=7.086)
    ctx.index["video"].update(width=1280, height=720)
    ctx.db.assets[SUPPLIED["storage_key"]] = dict(SUPPLIED, id=9)
    seen = {}

    def keep_out(c, e, a, b, why="the camera move"):
        seen["track"] = keepout.face_track(e, c.index, 1280, 720, a, b)
        return ["KEEP-OUT under " + why + ": graphic 'mg1' moved"]
    monkeypatch.setattr(motion_tools, "keep_out_under_camera", keep_out)
    res = agent_tools.add_overlay(ctx, SUPPLIED["storage_key"], 0, duration_s=7.09, fit="cover")
    assert res.startswith("EDL v"), res
    now = ctx.latest_edl()["json"]
    ov = now["overlays"][0]
    assert now.get("frame") is None, "the film takes the photo's (the upload's) 16:9 shape"
    assert not ov.get("fill") and ov["faces"] == heads and ov["picture_ar"]
    assert "frame now follows the picture" in res and "graphic 'mg1' moved" in res
    faces = [f for _t, fs in seen["track"] for f in fs]
    assert faces, "the photo's heads reach the keep-out"
    l, _t, r, _b = ov["source_crop"]
    x0 = (0.2 - l) / (r - l)
    assert any(abs(f[0] - x0) < 0.01 for f in faces)
    # the same photo over part of the film keeps the frame and is shown whole
    edl2 = default_edl(7.086)
    edl2["frame"] = {"ratio": "9:16", "mode": "crop"}
    ctx2 = _Ctx(edl2, duration=7.086)
    ctx2.index["video"].update(width=1280, height=720)
    ctx2.db.assets[SUPPLIED["storage_key"]] = dict(SUPPLIED, id=9)
    res = agent_tools.add_overlay(ctx2, SUPPLIED["storage_key"], 1, duration_s=3, fit="cover")
    now = ctx2.latest_edl()["json"]
    assert now["frame"]["ratio"] == "9:16" and now["overlays"][0]["fill"] == "contain"


def test_picture_face_boxes_follow_the_cover_crop_and_the_contained_fit():
    item = {"fit": "cover", "faces": [[0.45, 0.2, 0.55, 0.4]], "picture_ar": 16 / 9}
    (x0, y0, x1, y1), = keepout.picture_face_boxes(item, 1080, 1920)
    share = (9 / 16) / (16 / 9)                       # the centre crop keeps this share of the width
    assert abs(x0 - (0.45 - (0.5 - share / 2)) / share) < 0.01 and abs(y0 - 0.2) < 0.01
    contained = dict(item, fill="contain")
    (x0, y0, x1, y1), = keepout.picture_face_boxes(contained, 1080, 1920)
    band = 1080 / (16 / 9) / 1920
    assert abs(x0 - 0.45) < 0.01 and abs(y0 - ((1 - band) / 2 + 0.2 * band)) < 0.01
    # a contained picture with no face measured keeps the titles off itself
    rect, = keepout.picture_face_boxes(dict(contained, faces=None), 1080, 1920)
    assert abs(rect[1] - (1 - band) / 2) < 0.01 and abs(rect[3] - (1 + band) / 2) < 0.01
    assert keepout.picture_face_boxes({"fit": "cover"}, 1080, 1920) == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_render_shows_the_whole_contained_photo_in_a_portrait_film(tmp_path):
    import cv2
    import renderer
    src, out = tmp_path / "source.mp4", tmp_path / "result.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=gray:s=640x360:r=24:d=2", "-c:v", "libx264", "-threads", "1",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    pic = _wide_photo(tmp_path / "photo.png", 696, 368)
    edl = {"keep": [[0, 2]], "frame": {"ratio": "9:16", "mode": "crop"}, "overlays": [
        dict(id="ov1", asset_key="photo", kind="image", start=0, duration_s=2, fit="cover",
             fill="contain", faces=[[0.4, 0.1, 0.6, 0.5]], picture_ar=696 / 368)]}
    edl = validate_edl(edl, 2).model_dump()
    assert edl["overlays"][0]["fill"] == "contain"
    index = {"video": {"duration": 2, "width": 640, "height": 360, "fps": 24, "has_audio": False},
             "words": [], "sentences": [], "silences": [], "shots": []}
    renderer.render_edl(edl, index, str(src), str(out), str(tmp_path), True,
                        suppress_outro=True, asset_locals={"photo": str(pic)})
    probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)]))
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    width, height = v["width"], v["height"]
    assert height > width
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(out), "-frames:v", "1",
                                   "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo", "-"])
    frame = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3).astype(int)

    def px(x, y):
        return frame[int(height * y), int(width * x)]
    r, g, b = px(0.08, 0.5)
    assert r > 150 and g < 90 and b < 90, "the left of the photo (red) is in frame"
    r, g, b = px(0.92, 0.5)
    assert b > 150 and r < 90 and g < 90, "the right of the photo (blue) is in frame"
    r, g, b = px(0.5, 0.5)
    assert g > 150 and r < 90
    top = px(0.5, 0.08)
    assert 100 < top[1] < px(0.5, 0.5)[1] - 10, "a dimmed blurred copy fills above the photo"
    cv2.imwrite(str(tmp_path / "frame.png"), frame[..., ::-1].astype(np.uint8))


# ------------------------------------------------------------- printed text

CARD = [0.283, 0.574, 0.706, 0.64]          # QUALITY TOOLS, measured on p5590's card


def _text_ctx(samples, shots):
    return NS(has_main_video=True, duration=57.7,
              index={"video": {"width": 1920, "height": 1080, "duration": 57.7},
                     "shots": shots, "spatial": {"samples": samples}})


def _edl(frame, keep=((0.0, 28.66),)):
    return validate_edl({"keep": [list(k) for k in keep], "frame": frame}, 57.7).model_dump()


def _card_samples():
    walk = [{"t": t, "faces": [[0.4, 0.05, 0.5, 0.25]], "text": []} for t in (3.0, 9.0, 15.0)]
    card = [{"t": t, "faces": [], "text": [CARD]} for t in (27.0, 27.6, 28.2)]
    return walk + card


SHOTS = [{"start": 0.0, "end": 26.8}, {"start": 26.8, "end": 28.7}, {"start": 28.7, "end": 57.7}]


def test_a_crop_that_cuts_a_logo_card_fits_that_shot_whole():
    ctx = _text_ctx(_card_samples(), SHOTS)
    before = _edl(None)
    after = _edl({"ratio": "9:16", "mode": "crop", "focus_x": 0.52, "focus_y": 0.54})
    out, note = frame_fit.protect_printed_text(ctx, before, after)
    assert "PRINTED TEXT KEPT WHOLE" in note
    track = out["frame"]["focus_track"]
    assert len(track) == 1 and track[0]["mode"] == "pad_blur"
    assert track[0]["t0"] <= 27.0 and track[0]["t1"] >= 28.2 and track[0]["t0"] >= 26.0
    validate_edl(out, 57.7)
    # the talking shots keep the crop: no span over them
    import agent_tools
    assert agent_tools._crop_window_at(out, 9.0, 1920, 1080, 1080, 1920) is not None
    assert agent_tools._crop_window_at(out, 27.6, 1920, 1080, 1080, 1920) is None


def test_narrow_printed_text_slides_the_crop_to_hold_it():
    import agent_tools
    samples = [{"t": t, "faces": [], "text": [[0.62, 0.45, 0.78, 0.52]]} for t in (27.0, 27.6, 28.2)]
    ctx = _text_ctx(samples, SHOTS)
    after = _edl({"ratio": "9:16", "mode": "crop", "focus_x": 0.5})
    out, note = frame_fit.protect_printed_text(ctx, _edl(None), after)
    assert "slid" in note
    span, = out["frame"]["focus_track"]
    assert span["mode"] == "crop"
    win = agent_tools._crop_window_at(out, 27.6, 1920, 1080, 1080, 1920)
    assert win[0] <= 0.62 and win[2] >= 0.78


def test_text_in_a_face_shot_or_a_one_off_texture_or_an_unchanged_frame_is_left_alone():
    frame = {"ratio": "9:16", "mode": "crop", "focus_x": 0.52}
    with_face = [{"t": t, "faces": [[0.45, 0.2, 0.55, 0.4]], "text": [CARD]} for t in (27.0, 27.6)]
    out, note = frame_fit.protect_printed_text(_text_ctx(with_face, SHOTS), _edl(None), _edl(frame))
    assert note == "" and not out["frame"].get("focus_track")
    moving = [{"t": 27.0, "faces": [], "text": [[0.1, 0.3, 0.4, 0.35]]},
              {"t": 27.6, "faces": [], "text": [[0.6, 0.7, 0.9, 0.75]]}]
    out, note = frame_fit.protect_printed_text(_text_ctx(moving, SHOTS), _edl(None), _edl(frame))
    assert note == ""
    same = _edl(frame)
    out, note = frame_fit.protect_printed_text(_text_ctx(_card_samples(), SHOTS), same, same)
    assert note == "" and out is same


# ------------------------------------------------- the check's reframe finding

class _Writer:
    def __init__(self, edl, index=None):
        self.edl, self.index, self.has_main_video = edl, index or {}, True
        self.workdir, self.written = "/tmp", []

    def latest_edl(self):
        return {"version": 15 + len(self.written), "json": self.edl}

    def write_edl(self, edl, desc):
        self.edl = validate_edl(edl, 7.1).model_dump()
        self.written.append(desc)
        return f"EDL v{15 + len(self.written)}: {desc}"


def test_a_reframe_finding_on_a_cover_photo_is_repaired_by_the_product(monkeypatch):
    import motion_tools
    monkeypatch.setattr(motion_tools, "keep_out_under_camera", lambda *a, **k: [])
    edl = validate_edl({"keep": [[0, 7.086]], "frame": {"ratio": "9:16", "mode": "crop"}, "overlays": [
        {"id": "ov1", "asset_key": "images/1/p.jpeg", "kind": "image", "start": 0, "duration_s": 7.09,
         "fit": "cover", "faces": [[0.3, 0.1, 0.5, 0.4]], "picture_ar": 1.89}],
        "fx": [{"id": "ref_a", "type": "depth", "kind": "ken_burns", "start": 0, "end": 7.09,
                "stage": "screen", "source": {"kind": "asset", "asset_key": "images/1/p.jpeg"},
                "move": {"path": "push_in", "amount": 0.15}}]}, 7.1).model_dump()
    ctx = _Writer(edl, {"video": {"width": 1280, "height": 720, "duration": 7.086}})
    rows = [{"fix": "reframe", "at_s": 0.1, "what": "the 9:16 crop cuts off the girl's long hair"},
            {"fix": "respell", "at_s": 2.0, "what": "a name"}]
    notes = frame_fit.repair_framing(ctx, rows)
    assert notes and "FRAMING REPAIRED" in notes[0]
    assert ctx.edl["overlays"][0]["fill"] == "contain" and not ctx.edl["overlays"][0].get("source_crop")
    assert frame_fit.repair_framing(ctx, rows) == []          # already whole: nothing more to do


def test_a_reframe_finding_on_a_faceless_shot_fits_it(monkeypatch):
    import motion_tools
    monkeypatch.setattr(motion_tools, "keep_out_under_camera", lambda *a, **k: [])
    edl = _edl({"ratio": "9:16", "mode": "crop", "focus_x": 0.52})
    ctx = _Writer(edl, _text_ctx([{"t": 27.6, "faces": [], "text": []},
                                  {"t": 9.0, "faces": [[0.4, 0.1, 0.5, 0.3]], "text": []}], SHOTS).index)
    ctx.duration = 57.7
    ctx.write_edl = lambda e, d: (setattr(ctx, "edl", validate_edl(e, 57.7).model_dump()),
                                  ctx.written.append(d), "EDL v16: ok")[-1]
    notes = frame_fit.repair_framing(ctx, [{"fix": "reframe", "at_s": 27.6, "what": "logo cut"}])
    assert notes
    span, = ctx.edl["frame"]["focus_track"]
    assert span["mode"] == "pad_blur" and span["t0"] <= 27.6 <= span["t1"]
    # a reframe finding on a person's shot stays the editor's
    assert frame_fit.repair_framing(ctx, [{"fix": "reframe", "at_s": 9.0, "what": "head cut"}]) == []


def test_the_ask_check_hands_its_reframe_finding_to_the_product(monkeypatch):
    """p5740: open=[] and one unasked 'reframe' row; the editor answered with a question and the film
    shipped cropped. The check's finding is now repaired by the product before the editor's pass."""
    import agent_loop
    from score import asks
    led = asks.settle({"lang": "en", "asks": [{"said": "hair down version as replaced of the original",
                                               "want": "the hair-down photo replaces the picture", "kind": "edit",
                                               "items": [], "how": "look", "where": "", "pass": ""}]},
                      {"keep": [[0.0, 7.086]]})
    led["cfg"] = {"check": True}

    class Ctx(NS):
        def latest_edl(self):
            return {"version": self.version, "json": {"keep": [[0.0, 7.086]]}}
    ctx = Ctx(version=15, ask_ledger=led, ask_verdict=None,
              last_preview={"edl_version": 15, "asset_id": 1}, versions_written=[15])
    monkeypatch.setattr(asks, "check", lambda *a, **k: {
        "asks": [{"id": "a1", "state": "done", "seen": "the photo", "line": "l"}],
        "unasked": [{"what": "the 9:16 crop cuts off the girl's long hair", "at_s": 0.1, "fix": "reframe",
                     "evidence": "frame 0.1 s", "items": []}], "usage": {}})
    monkeypatch.setattr(agent_loop, "_turn_change_list", lambda c: "")
    calls = []

    def repair(c, rows):
        calls.append([r["fix"] for r in rows])
        return ["FRAMING REPAIRED by the product: picture ov1 at 0-7.09s is now shown whole"]
    monkeypatch.setattr(frame_fit, "repair_framing", repair)
    note = agent_loop._asks_check(ctx, "Should I reframe the photo?")
    assert note.startswith("FRAMING REPAIRED") and calls == [["reframe"]]
    agent_loop._asks_check(ctx, "another draft")          # the same version is repaired once
    assert len(calls) == 1
