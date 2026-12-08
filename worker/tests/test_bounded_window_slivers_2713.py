"""P0 #2713 / #1932 / #787 (8 Dec 2026): the windowed final of p6604 (job
144133) cut windows on the frame grid while its clip edges were off the grid,
so window 7 opened on 0.007 s of a 4K phone clip. That sliver decoded to no
picture, its source pass failed (ffv1 "Could not open encoder before EOF",
exit 234) and the final failed three times. Slivers also made 9-clip windows
that took the slow clip-by-clip path. A canvas window's sub-frame pieces now
fold into their neighbour, keeping the window's length."""
import render_plan
import stitch
from schemas import validate_edl
from timeline import Timeline


def clip(i, ss, d):
    return dict(id=f"i{i}", kind="video", asset_key=f"c{i}.mp4",
                at_output_s=0.0, source_start_s=ss, duration_s=d, mute=True)


def test_leading_sliver_goes_to_the_next_clips_head():
    out = render_plan.fold_subframe_clips(
        [clip(0, 17.993, 0.007), clip(1, 17.0, 5.06), clip(2, 0, 4)], 30)
    assert [x["id"] for x in out] == ["i1", "i2"]
    assert out[0]["source_start_s"] == 16.993 and out[0]["duration_s"] == 5.067
    assert abs(sum(x["duration_s"] for x in out) - 9.067) < 1e-9


def test_trailing_sliver_goes_to_the_previous_clips_tail():
    out = render_plan.fold_subframe_clips(
        [clip(0, 56.0, 6.68), clip(1, 2.0, 0.013)], 30)
    assert len(out) == 1 and out[0]["source_start_s"] == 56.0
    assert out[0]["duration_s"] == 6.693


def test_a_head_without_earlier_source_extends_instead():
    out = render_plan.fold_subframe_clips(
        [clip(0, 3.0, 0.01), clip(1, 0.0, 2.0)], 30)
    assert out[0]["source_start_s"] == 0.0 and out[0]["duration_s"] == 2.01


def test_whole_frames_are_untouched():
    items = [clip(0, 1.0, 0.034), clip(1, 0, 2.0)]
    assert render_plan.fold_subframe_clips(items, 30) == items


def test_p6604_shape_windows_have_no_subframe_clip():
    # 74 back-to-back clips with off-grid edges after 13.06 s of main, like p6604.
    durs = [37.92 - 24.86, 2.49, 8.89, 2.22, 8.89, 6.66, 13.35, 8.87, 11.11,
            16.69, 9.97, 5.56, 5.55, 8.9, 6.67]
    durs = (durs[1:] * 5)[:74]
    edl = validate_edl({"keep": [[0.0, 13.06]],
                        "inserts": [dict(clip(k, 1.0, d), at_output_s=13.06)
                                    for k, d in enumerate(durs)]}, 60.0
                       ).model_dump()
    tl = Timeline(edl["keep"], edl["inserts"], edl.get("speed"))
    reads = [(a, b) for _i, (a, b) in __import__("timeline").insert_windows(
        edl["inserts"], tl).items()]
    windows = render_plan.bounded_windows(tl.out_duration, 30, reads, [], 8)
    assert windows
    slivers = 0
    for a, b in windows:
        w = stitch.window_edl(edl, tl, a, b, fps=30, render_fragment=True)
        if w.get("keep"):
            continue
        slivers += sum(1 for x in w["inserts"] if x["duration_s"] < 1 / 30)
        folded = render_plan.fold_subframe_clips(w["inserts"], 30)
        assert all(x["duration_s"] >= 1 / 30 - 1e-6 for x in folded)
        assert abs(sum(x["duration_s"] for x in folded)
                   - sum(x["duration_s"] for x in w["inserts"])) < 1e-6
        assert len(folded) <= 8
    assert slivers, "the shape must reproduce the sliver the fix removes"
