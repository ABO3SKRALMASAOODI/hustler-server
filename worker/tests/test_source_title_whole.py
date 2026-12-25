"""p6932 (#3610): a chat turn's 9:16 crop must keep the upload's own printed title whole.

The 16:9 Roblox clip opens with its own typed title, "MOSTRANDO A GAMEPLAY DO CRAZY RUMBLE", 0.06-0.98 of the
width at height 0.19-0.30; a 9:16 crop holds 0.25 of the width. auto_reframe's per-shot track cropped that shot
(v21) and the editor's later set_frame crops did too: the film read "GAMEPLAY DO". The spatial rows below are
p6932's own index samples (0-17 s), text boxes only. Every crop written now fits the title's span and crops after.

Run:  python -m pytest tests/test_source_title_whole.py -q     (from worker/)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_tools                                            # noqa: E402
from schemas import default_edl, validate_edl                 # noqa: E402
from score import source_guard                                # noqa: E402

DUR = 57.12
ROWS = [{"t": 0.12, "text": [[0.0563, 0.0139, 0.2604, 0.0972], [0.7875, 0.0324, 0.9292, 0.0741], [0.2208, 0.8657, 0.775, 0.9722]]}, {"t": 0.5, "text": [[0.0563, 0.0139, 0.2604, 0.0972], [0.7875, 0.0324, 0.9292, 0.0741], [0.0604, 0.1944, 0.1625, 0.287], [0.2208, 0.8657, 0.775, 0.9907]]}, {"t": 1.5, "text": [[0.0563, 0.0139, 0.2604, 0.0972], [0.7875, 0.0324, 0.9313, 0.0741], [0.0625, 0.1898, 0.85, 0.2917], [0.2229, 0.8657, 0.775, 0.9722]]}, {"t": 2.5, "text": [[0.0563, 0.0139, 0.2604, 0.0972], [0.7875, 0.0324, 0.9313, 0.0741], [0.0625, 0.1898, 0.9833, 0.2917], [0.2938, 0.625, 0.5687, 0.6898], [0.2208, 0.8657, 0.775, 0.9722]]}, {"t": 3.08, "text": [[0.0, 0.0231, 0.3187, 0.1065], [0.4292, 0.125, 0.5729, 0.1759], [0.0625, 0.1898, 0.9812, 0.3009], [0.0146, 0.3194, 0.6479, 0.7917]]}, {"t": 3.5, "text": [[0.55, 0.0046, 0.7917, 0.0602], [0.0563, 0.0231, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.0, 0.3889, 0.5396, 0.7963], [0.0563, 0.8843, 0.3979, 1.0]]}, {"t": 4.5, "text": [[0.0583, 0.0231, 0.2042, 0.0787], [0.4292, 0.125, 0.5729, 0.1759], [0.0, 0.3241, 0.5437, 0.8565], [0.0333, 0.8843, 0.475, 1.0]]}, {"t": 5.5, "text": [[0.0563, 0.0231, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.0, 0.3102, 0.5437, 0.8657], [0.0312, 0.8843, 0.5375, 1.0]]}, {"t": 6.5, "text": [[0.0563, 0.0231, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.0, 0.3241, 0.5437, 1.0]]}, {"t": 7.5, "text": [[0.0042, 0.0, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.0271, 0.2963, 0.6792, 0.6296]]}, {"t": 8.5, "text": [[0.0042, 0.0, 0.2042, 0.0833], [0.4271, 0.125, 0.5708, 0.213], [0.0771, 0.2454, 0.8208, 0.7176]]}, {"t": 9.5, "text": [[0.0042, 0.0, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.2229, 0.3056, 0.9625, 0.7083]]}, {"t": 10.5, "text": [[0.0042, 0.0, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.0896, 0.3148, 0.8021, 0.7176]]}, {"t": 11.5, "text": [[0.0563, 0.0231, 0.2042, 0.0833], [0.4125, 0.125, 0.5729, 0.1759], [0.1688, 0.2824, 0.9625, 0.7454]]}, {"t": 12.5, "text": [[0.0563, 0.0231, 0.2042, 0.0833], [0.4292, 0.125, 0.5708, 0.1759], [0.2771, 0.3472, 0.6729, 0.6204], [0.3896, 0.6204, 0.6583, 0.7315], [0.3146, 0.7454, 0.775, 1.0]]}, {"t": 13.04, "text": [[0.0563, 0.0231, 0.2042, 0.0833], [0.4271, 0.1204, 0.5938, 0.1759], [0.2625, 0.2824, 0.7292, 0.4074], [0.475, 0.4676, 0.7333, 0.713], [0.1479, 0.5787, 0.3979, 0.7037], [0.0042, 0.8843, 0.3708, 1.0]]}, {"t": 13.5, "text": [[0.0563, 0.0231, 0.2042, 0.0833], [0.4271, 0.1204, 0.5958, 0.1898], [0.2146, 0.2269, 0.8208, 0.4259], [0.4813, 0.4444, 0.65, 0.5602], [0.1271, 0.6157, 0.2188, 0.6759], [0.3063, 0.6343, 0.5042, 0.7407], [0.0, 0.8981, 0.2812, 1.0], [0.5917, 0.8981, 0.9187, 1.0]]}, {"t": 14.5, "text": [[0.6583, 0.0, 0.9917, 0.0556], [0.0563, 0.0231, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.225, 0.3333, 0.8458, 0.6713], [0.6875, 0.9028, 1.0, 1.0], [0.0, 0.9167, 0.2333, 1.0]]}, {"t": 15.04, "text": [[0.825, 0.0046, 0.9917, 0.0509], [0.0563, 0.0231, 0.2042, 0.0833], [0.4292, 0.125, 0.5729, 0.1759], [0.3479, 0.4861, 1.0, 0.7963], [0.4979, 0.5231, 0.7021, 0.5972], [0.3125, 0.8935, 0.6792, 1.0]]}, {"t": 15.5, "text": [[0.0563, 0.0231, 0.2042, 0.0833], [0.3667, 0.125, 0.5729, 0.1898], [0.4625, 0.2454, 0.7312, 0.3472], [0.3875, 0.4907, 1.0, 0.8148], [0.7708, 0.8843, 1.0, 1.0]]}, {"t": 16.5, "text": [[0.0563, 0.0093, 0.2104, 0.088], [0.4021, 0.1157, 0.7021, 0.2361], [0.9083, 0.3935, 1.0, 0.5], [0.25, 0.4676, 0.925, 0.7731], [0.3146, 0.8843, 0.9271, 1.0]]}]
CUTS = [2.96, 12.04, 14.04]


class _Ctx:
    def __init__(self):
        self.project_id = 1
        self.duration = DUR
        self.has_main_video = True
        self.workdir = None
        edges = [0.0, *CUTS, DUR]
        self.index = {"video": {"duration": DUR, "width": 1920, "height": 864, "fps": 25.0},
                      "shots": [{"id": i + 1, "start": a, "end": b} for i, (a, b) in enumerate(zip(edges, edges[1:]))],
                      "spatial": {"v": 3, "sample_step_s": 1.0, "samples": ROWS},
                      "words": [], "sentences": [], "silences": []}
        self.written = []
        self._edl = validate_edl(default_edl(DUR), DUR).model_dump()

    def clamp(self, t):
        return round(min(max(float(t), 0.0), self.duration), 2)

    def latest_edl(self):
        return {"version": len(self.written) + 1, "json": self._edl}

    def write_edl(self, edl, desc):
        self._edl = validate_edl(dict(edl), self.duration).model_dump()
        self.written.append(desc)
        return f"EDL v{len(self.written)}: {desc}"


def _mode_at(frame, t):
    for sp in frame.get("focus_track") or []:
        if sp["t0"] <= t <= sp["t1"]:
            return sp.get("mode") or frame["mode"]
    return frame["mode"]


def test_the_title_is_a_fixed_line_and_gameplay_boxes_are_not():
    spans = source_guard.fixed_line_spans(ROWS, .253, 1., CUTS, DUR)
    assert len(spans) == 1
    a, b, line = spans[0]
    assert a == 0.0 and 3.08 < b < 3.5          # the title is on screen to 3.08 s, gone at 3.5 s
    assert line[0] < .07 and line[2] > .95      # the whole title line, not a piece of it


def test_an_authored_crop_fits_the_title_span_and_crops_after_it():
    ctx = _Ctx()
    res = agent_tools.set_frame(ctx, "9:16", "crop", focus_x=0.509, focus_y=0.5)
    assert res.startswith("EDL v")
    frame = ctx._edl["frame"]
    for t in [x / 2 for x in range(0, 7)]:      # every 0.5 s while the title is on screen
        assert _mode_at(frame, t) == "pad_blur", t
    for t in (3.5, 6.0, 13.0, 30.0):
        assert _mode_at(frame, t) == "crop", t
    assert "SOURCE TEXT KEPT WHOLE" in res and "not one of your text items" in res


def test_a_per_shot_track_that_crops_the_title_shot_is_fitted_there():
    ctx = _Ctx()                                 # v21's track: shot 1 cropped, the rest fitted
    track = [{"t0": 0.0, "t1": 2.96, "x": .509, "y": .361, "mode": "crop"},
             {"t0": 2.96, "t1": 23.25, "x": .509, "y": .361, "mode": "crop"}]
    agent_tools.set_frame(ctx, "9:16", "crop", focus_x=.509, focus_y=.361, focus_track=track)
    frame = ctx._edl["frame"]
    assert all(_mode_at(frame, t) == "pad_blur" for t in (0.0, 1.5, 2.8, 3.0, 3.08))
    assert _mode_at(frame, 4.0) == "crop" and _mode_at(frame, 20.0) == "crop"
    # the aim of the span the title shared is kept for the part after it
    after = [sp for sp in frame["focus_track"] if sp["t0"] <= 5.0 <= sp["t1"]][0]
    assert (after["x"], after["y"]) == (.509, .361)


def test_a_fitted_frame_is_left_alone():
    ctx = _Ctx()
    agent_tools.set_frame(ctx, "9:16", "pad_blur")
    assert not ctx._edl["frame"].get("focus_track")


def test_the_preview_names_the_source_text_on_the_program_clock():
    ctx = _Ctx()
    agent_tools.set_frame(ctx, "9:16", "crop", focus_x=0.509, focus_y=0.5)
    note = agent_tools._source_text_note(ctx, ctx.latest_edl())
    assert "SOURCE PICTURE TEXT" in note and "program 0.0-3.3s" in note and "shown whole" in note
