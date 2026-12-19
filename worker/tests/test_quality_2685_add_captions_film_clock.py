"""#2685 (p6871, 18 Dec 2026): a 45 s narration laid over 27.7 s of footage
and 17 s of inserted clips. add_captions refused every line over the clips
("entirely cut from the current program") and the film went out captioned to
30.5 s. Lines the source clock cannot hold are carried on the film's clock as
subtitle text; a hair past the end is clamped; nothing is refused."""
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import agent_tools  # noqa: E402

SOURCE = 30.853
# p6871 v44: 27.74 s of footage, a 1.3 s opener, clips at 27.74 s (17 s in all)
P6871 = {"keep": [[0.2, 4.64], [5.0, 11.6], [12.6, 18.0], [18.1, 24.0], [25.3, 30.7]],
         "inserts": [{"id": "spine0", "kind": "video", "asset_key": "a", "at_output_s": 0.0, "duration_s": 1.3},
                     {"id": "ins_img9175", "kind": "video", "asset_key": "b", "at_output_s": 27.74, "duration_s": 6.4},
                     {"id": "ins_img9176", "kind": "video", "asset_key": "c", "at_output_s": 27.74, "duration_s": 6.5},
                     {"id": "ins1", "kind": "video", "asset_key": "d", "at_output_s": 27.74, "duration_s": 2.8}],
         "effects": {}}


class _Ctx:
    has_main_video = True
    duration = SOURCE

    def __init__(self):
        self._row = {"version": 44, "json": copy.deepcopy(P6871)}
        self.edit_plan = None
        self.index = {"words": []}

    def latest_edl(self):
        return self._row

    def write_edl(self, edl, desc):
        old = self._row["version"]
        self._row = {"version": old + 1, "json": copy.deepcopy(edl)}
        return f"EDL v{old} -> v{old + 1}: {desc}"

    @staticmethod
    def clamp(value):
        return round(min(max(float(value), 0.0), SOURCE), 2)


def test_lines_over_the_clips_are_carried_to_the_last_narrated_word():
    ctx = _Ctx()
    items = [{"text": "पहिलो", "start": 15.97, "end": 17.57},
             {"text": "दोस्रो", "start": 33.49, "end": 36.0},
             {"text": "तेस्रो", "start": 40.2, "end": 44.6},
             {"text": "अन्तिम", "start": 44.6, "end": 45.3}]
    out = agent_tools.add_captions(ctx, items=items)
    assert out.startswith("EDL v44 -> v45"), out
    assert "CAPTIONS ON THE FILM'S CLOCK" in out
    edl = ctx.latest_edl()["json"]
    assert [c["text"] for c in edl["captions"]] == ["पहिलो"]
    subs = [t for t in edl["texts"] if t["id"].startswith("tx.cap.")]
    assert [(t["text"], t["start"], t["template"]) for t in subs] == [
        ("दोस्रो", 33.49, "subtitle"), ("तेस्रो", 40.2, "subtitle"),
        ("अन्तिम", 44.6, "subtitle")]
    prog = 27.74 + 1.3 + 6.4 + 6.5 + 2.8
    assert abs(subs[-1]["end"] - prog) < 0.02          # clamped, reported
    assert "ended at the film's end, asked 45.3s" in out


def test_a_line_wholly_past_the_film_is_reported_and_the_rest_saves():
    ctx = _Ctx()
    out = agent_tools.add_captions(ctx, items=[
        {"text": "a", "start": 16.0, "end": 17.0},
        {"text": "b", "start": 50.0, "end": 51.0}])
    assert out.startswith("EDL v44 -> v45"), out
    assert "starts where the film ends" in out
    assert "CORRECTION NEEDED" not in out
