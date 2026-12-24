"""An insert saved at a cut's rounded time plays AT that cut (P0 #77, p6878).

Cuts can sit on half-hundredths (244.335 s) while at_output_s is stored in
hundredths, so the saved position can be a few ms past the cut it names.
"""
import copy

import pytest

import stitch
from schemas import validate_edl
from timeline import Timeline, insert_windows

SRC_S = 1459.354


def _ins(n, at, dur=0.2):
    return {"id": f"ins{n}", "fit": "crop", "kind": "video",
            "asset_key": "generated_video/1/g.mp4",
            "duration_s": dur, "at_output_s": at}


def _edl(keep, inserts, end):
    return validate_edl({
        "keep": keep, "inserts": inserts,
        "effects": {"zooms": [], "stylize": [
            {"id": "st1", "kind": "grain", "start": 0.0, "end": end,
             "intensity": 0.3}]}}, SRC_S).model_dump()


# The customer's saved versions 44 and 57.
V44 = ([[0.0, 244.335], [244.655, 526.64], [527.12, 823.9], [823.9, 1120.5],
        [1120.5, 1264.775], [1265.77, 1443.92], [1444.24, 1445.28]],
       [_ins(1, 823.11), _ins(2, 1119.71)], 1443.17, [3, 4])
V57 = ([[0.0, 98.39], [98.39, 196.89], [196.89, 244.335], [244.655, 294.92],
        [294.92, 526.64], [527.12, 823.9], [823.9, 1120.5],
        [1120.5, 1264.775], [1265.77, 1443.92], [1444.24, 1445.28]],
       [_ins(1, 98.39), _ins(2, 196.89), _ins(3, 294.61)], 1443.16, [1, 2, 4])


def _tl(edl):
    return Timeline(edl["keep"], edl["inserts"], edl["speed"] or [])


@pytest.mark.parametrize("keep,inserts,end,before", [V44, V57])
def test_every_block_follows_the_last_without_gap_or_overlap(
        keep, inserts, end, before):
    edl = _edl(keep, inserts, end)
    tl = _tl(edl)
    wins = insert_windows(edl["inserts"], tl)
    # each insert ends where the segment it was placed in front of starts
    for item, seg in zip(edl["inserts"], before):
        assert wins[item["id"]][1] == pytest.approx(tl.offsets[seg], abs=0.011)
    blocks = sorted([(o, o + n) for o, n in zip(tl.offsets, tl.seg_out_len)]
                    + [(a, a + d) for a, d in tl.insert_positions()])
    assert blocks[0][0] == 0.0
    for (_, prev_end), (start, _) in zip(blocks, blocks[1:]):
        assert start == pytest.approx(prev_end, abs=1e-6)
    assert blocks[-1][1] == pytest.approx(tl.out_duration, abs=1e-6)


@pytest.mark.parametrize("keep,inserts,end,before", [V44, V57])
def test_every_proof_window_of_a_valid_edit_is_valid(
        keep, inserts, end, before):
    edl = _edl(keep, inserts, end)
    tl = _tl(edl)
    for length in (2.5, 12.0, 25.0):
        a = 0.0
        while a + length < tl.out_duration:
            b = round(a + length, 3)
            piece = stitch.window_edl(edl, tl, a, b, keep_audio=True, fps=30,
                                      render_fragment=True)
            if piece["keep"]:
                validate_edl(copy.deepcopy(piece), SRC_S, render_fragment=True)
            a = round(a + 1.37, 3)


def test_the_renderer_order_puts_the_insert_at_its_own_cut():
    edl = _edl(*V44[:3])
    tl = _tl(edl)
    pre = 0.0
    for i, length in enumerate(tl.seg_out_len):
        due = [at for at, _ in tl.ins if at <= pre + 1e-6]
        assert len(due) == (0 if i < 3 else 1 if i < 4 else 2)
        pre += length


def test_a_position_that_names_no_cut_is_left_alone():
    tl = Timeline([[0.0, 5.0], [6.0, 10.0]], [_ins(1, 3.0)])
    assert tl.ins == [(3.0, 0.2)]


def test_two_inserts_on_one_cut_keep_their_order_and_a_speed_change_counts():
    keep = [[0.0, 10.005], [20.0, 30.0]]
    speed = [{"id": "s", "start": 0.0, "end": 10.005, "factor": 2.0}]
    tl = Timeline(keep, [_ins(1, 5.0, 1.0), _ins(2, 5.0, 2.0)], speed)
    assert [d for _, d in tl.insert_positions()] == [1.0, 2.0]
    assert tl.offsets[1] == pytest.approx(5.0025 + 3.0)
