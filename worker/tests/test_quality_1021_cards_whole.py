"""#1021 #3673 #3422 (p6944, p6875; 26 Dec 2026): the customer's finished 4:5 cards were placed
full-frame with fit 'cover' and cut through their own text in 9:16 and in 16:9; captions printed
over the cards' text; cropped inserts were padded with black."""
import os
import shutil
import subprocess
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

import caption_place
import card_fit
import renderer


def _card(w=800, h=1000, lines=("SOMA 2014", "2.110 ISCI HAYATINI", "KAYNAK: ISIG MECLISI"),
          bg=(32, 24, 160)):
    """A finished card like p6944's: a heading at the top, a line, a source line at the foot."""
    img = np.empty((h, w, 3), np.uint8)
    img[:] = bg
    for n, text in enumerate(lines):
        cv2.putText(img, text, (int(w * 0.03), int(h * (0.1 + 0.42 * n))), cv2.FONT_HERSHEY_DUPLEX,
                    w / 455.0, (255, 255, 255), max(2, w // 300), cv2.LINE_AA)
    return img


def test_text_to_the_edges_of_a_4_5_card_is_cut_by_a_9_16_and_a_16_9_cover():
    img = _card()
    text, colour = card_fit.measure(img)
    assert text is not None and text[0] < 0.06 and text[1] < 0.08 and text[3] > 0.9
    assert colour == (32, 24, 160)
    assert card_fit.is_cut(text, card_fit.cover_rect((800, 1000), (1080, 1920)))
    assert card_fit.is_cut(text, card_fit.cover_rect((800, 1000), (1920, 1080)))


def test_the_plate_shows_the_whole_card_on_its_own_colour_clear_of_the_captions():
    img = _card()
    out, where = card_fit.plate(img, (1080, 1920), (32, 24, 160), band=(0.745, 0.855))
    H, W = out.shape[:2]
    assert abs(W / H - 1080 / 1920) < 0.01
    assert where[3] <= 0.745 and where[0] >= 0 and where[2] <= 1
    # the plate's background continues the card's own edge colour: no black bars
    assert tuple(int(v) for v in out[5, 5]) == (32, 24, 160)
    assert tuple(int(v) for v in out[H - 5, W // 2]) == (32, 24, 160)


class _Db:
    def __init__(self, assets):
        self.assets = assets

    def run(self, fn, *args, **kw):
        if fn.__name__ == "asset_by_key":
            return self.assets.get(args[1])
        if fn.__name__ == "insert_asset":
            _pid, kind, key = args[:3]
            self.assets[key] = {"storage_key": key, "kind": kind, "meta": kw.get("meta") or {}}
            return None
        raise AssertionError(fn.__name__)


def _ctx(tmp_path, monkeypatch, img):
    import storage
    src = tmp_path / "card.png"
    cv2.imwrite(str(src), img)
    store = {"uploads/card.png": str(src)}
    monkeypatch.setattr(storage, "download_to", lambda key, path, **k: shutil.copyfile(store[key], path))
    monkeypatch.setattr(storage, "upload_file", lambda path, key, ct: store.__setitem__(key, path))
    db = _Db({"uploads/card.png": {"storage_key": "uploads/card.png", "kind": "image_ref",
                                   "meta": {"filename": "card.png"}}})
    return NS(db=db, project_id=6944, workdir=str(tmp_path / "wd"),
              index={"video": {"width": 3840, "height": 2160}}), store


def _edl(ratio, captions=True):
    edl = {"keep": [[0.0, 30.0]], "frame": {"ratio": ratio},
           "overlays": [{"id": "ov1", "asset_key": "uploads/card.png", "kind": "image", "start": 2.0,
                         "duration_s": 4.0, "fit": "cover", "x": .5, "y": .5, "scale": 1.0}]}
    if captions:
        edl["captions"] = {"mode": "from_transcript"}
    return edl


def test_a_batch_or_tool_write_redraws_a_cut_card_and_the_frame_change_redraws_it_again(tmp_path, monkeypatch):
    ctx, store = _ctx(tmp_path, monkeypatch, _card())
    before = {"keep": [[0.0, 30.0]], "frame": {"ratio": "9:16"}}
    after, note = card_fit.repair(ctx, before, _edl("9:16"))
    ov = after["overlays"][0]
    assert ov["asset_key"].startswith("fetched/6944/card/") and "whole" in note
    plate = cv2.imread(store[ov["asset_key"]])
    assert abs(plate.shape[1] / plate.shape[0] - 1080 / 1920) < 0.01
    assert ov["text_box"] and abs(ov["text_box_ar"] - 0.5625) < 0.001
    assert ctx.db.assets[ov["asset_key"]]["meta"]["card_of"] == "uploads/card.png"
    # the edit goes to 16:9 (p6944's landscape ending): the plate is drawn again, from the original
    wide = dict(after, frame={"ratio": "16:9"})
    again, note2 = card_fit.repair(ctx, after, wide)
    ov2 = again["overlays"][0]
    assert ov2["asset_key"] != ov["asset_key"] and "whole" in note2
    plate2 = cv2.imread(store[ov2["asset_key"]])
    assert abs(plate2.shape[1] / plate2.shape[0] - 16 / 9) < 0.01
    assert ctx.db.assets[ov2["asset_key"]]["meta"]["card_of"] == "uploads/card.png"


def test_a_photo_without_text_keeps_its_cover(tmp_path, monkeypatch):
    img = np.zeros((1000, 800, 3), np.uint8)
    cv2.circle(img, (400, 500), 300, (90, 160, 40), -1)
    ctx, _store = _ctx(tmp_path, monkeypatch, img)
    after, note = card_fit.repair(ctx, {"frame": {"ratio": "9:16"}}, _edl("9:16"))
    assert after["overlays"][0]["asset_key"] == "uploads/card.png" and note == ""
    assert after["overlays"][0]["text_box"] == []


def test_captions_treat_a_cards_text_as_an_obstacle_only_at_its_frame_and_time():
    edl = _edl("9:16")
    edl["overlays"][0].update(text_box=[0.1, 0.3, 0.9, 0.5], text_box_ar=0.5625)
    assert caption_place.overlay_text_zones(edl, 1080, 1920, 2.5, 3.0)
    assert caption_place.overlay_text_zones(edl, 1080, 1920, 7.0, 8.0) == []
    assert caption_place.overlay_text_zones(edl, 1920, 1080, 2.5, 3.0) == []


def test_the_overlay_keeps_its_text_box_through_validation():
    from schemas import validate_edl
    edl = _edl("9:16")
    edl["overlays"][0].update(text_box=[0.1, 0.3, 0.9, 0.5], text_box_ar=0.5625)
    out = validate_edl(edl, 30.0).model_dump()
    assert out["overlays"][0]["text_box"] == [0.1, 0.3, 0.9, 0.5]


def test_a_cropped_insert_fills_the_frame_instead_of_black_bars(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    f = renderer.crop_fill_filter((0.3, 0.2, 0.7, 0.6), 1080 / 1920)
    out = tmp_path / "o.png"
    # a 16:9 clip, region of 0.4 x 0.4: grown to 9:16 inside the clip, then cover-fit 1080x1920
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:d=1",
                    "-vf", f + ",scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
                    "-frames:v", "1", str(out)], check=True)
    img = cv2.imread(str(out))
    assert img.shape[:2] == (1920, 1080)
    # no black band at the top or bottom
    assert img[:40].mean() > 20 and img[-40:].mean() > 20
    probe = subprocess.run(["ffmpeg", "-v", "info", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:d=1",
                            "-vf", f + ",showinfo", "-frames:v", "1", "-f", "null", "-"],
                           capture_output=True, text=True)
    assert "768x1080" in probe.stderr
