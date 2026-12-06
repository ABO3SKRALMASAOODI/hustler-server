"""#2470 (p6594, 5 Dec 2026): "Remove the sticker" on a 7.2 s clip: nothing located the named
object, so the agent guessed 15 erase rectangles by eye, removed 10, rendered 20 previews and
ended on "I could not confirm". erase_region(object=...) now locates the object on sampled frames
(one look by the vision model), tracks the boxes into windowed regions and erases those, so the
residue measure reads inside the object's own box."""
import os
import shutil
import subprocess

import pytest

import object_locate

HAVE_FFMPEG = bool(shutil.which("ffmpeg"))


def _vision_for(box_at):
    """A stand-in vision model that boxes the object where ``box_at(t)`` says."""
    def vision(prompt, frames, **kw):
        times = [float(n.split("=")[1].rstrip("s")) for n in kw["image_names"]]
        rows = []
        for i, t in enumerate(times):
            b = box_at(t)
            rows.append({"frame": i + 1, "visible": b is not None, "box": b})
        import json
        return "```json\n" + json.dumps({"frames": rows}) + "\n```"
    return vision


def test_a_still_sticker_is_one_region_over_the_window():
    found, _ = object_locate.ask("the sticker", ["a"] * 8, object_locate.sample_times(0, 7.2),
                                 vision=_vision_for(lambda t: [0.05, 0.66, 0.2, 0.78]))
    regions = object_locate.tracks(found, 0.0, 7.2)
    assert len(regions) == 1
    r = regions[0]
    assert r["fill"] == "box" and r["start"] == 0.0 and r["end"] == 7.2
    # grown by the margin around the measured box, never smaller than it
    assert r["x"] < 0.05 and r["y"] < 0.66 and r["x"] + r["w"] > 0.2 and r["y"] + r["h"] > 0.78


def test_an_object_that_moves_away_splits_into_tracks_with_their_own_seconds():
    def at(t):
        if t < 3:
            return [0.1, 0.1, 0.2, 0.2]
        if t < 5:
            return None
        return [0.7, 0.7, 0.85, 0.85]
    found, _ = object_locate.ask("logo", ["a"] * 8, object_locate.sample_times(0, 8),
                                 vision=_vision_for(at))
    regions = object_locate.tracks(found, 0.0, 8.0)
    assert len(regions) == 2
    assert regions[0]["end"] <= 3.5 and regions[1]["start"] >= 4.5


def test_boxes_on_a_thousand_grid_and_unordered_corners_are_read():
    assert object_locate._clean_box([200, 660, 50, 780]) == pytest.approx((0.05, 0.66, 0.2, 0.78))
    assert object_locate._clean_box(None) is None
    assert object_locate._clean_box([0.3, 0.3, 0.3, 0.4]) is None


@pytest.mark.skipif(not HAVE_FFMPEG, reason="no ffmpeg")
def test_erase_region_by_name_erases_the_located_box(tmp_path, monkeypatch):
    import agent_tools
    src = str(tmp_path / "clip.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=320x240:r=25:d=4", "-pix_fmt", "yuv420p", src], check=True)

    class Ctx:
        duration = 4.0
        has_main_video = True
        workdir = str(tmp_path)

        def proxy_path(self):
            return src

        def latest_edl(self):
            return {"version": 1, "json": {"keep": [[0, 4]]}}

    seen = {}

    def fake_patches(ctx, items, what, drop=None):
        seen["items"] = items
        return "EDL v1 -> v2: " + what
    monkeypatch.setattr(agent_tools, "_apply_patches", fake_patches)
    monkeypatch.setattr(agent_tools, "_no_original_refusal", lambda *a: None)
    monkeypatch.setattr(agent_tools, "_superseded_patches", lambda *a: [])
    import face_guard
    monkeypatch.setattr(face_guard, "erase_split", lambda ctx, items: (items, []))
    import llm
    monkeypatch.setattr(llm, "ask_vision", _vision_for(lambda t: [0.05, 0.66, 0.2, 0.78]))
    out = agent_tools.erase_region(Ctx(), object="the yellow sticker")
    assert out.startswith("EDL v"), out
    assert "LOCATED 'the yellow sticker' on 8 of 8 frames" in out
    (item,) = seen["items"]
    assert item["fill"] == "box" and item["x"] < 0.05 and item["y"] + item["h"] > 0.78
    assert not [p for p in os.listdir(tmp_path) if p.startswith("locate_")]
    # not found: nothing written, and the result says where it looked
    monkeypatch.setattr(llm, "ask_vision", _vision_for(lambda t: None))
    seen.clear()
    out = agent_tools.erase_region(Ctx(), object="a dragon")
    assert "not visible on any of the 8 frames" in out and "items" not in seen
