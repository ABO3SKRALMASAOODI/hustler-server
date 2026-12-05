"""#2109: a first-film proof window clipping an animated overlay.

Production (30 Nov-1 Dec 2026, jobs 141027 / 141259 / 141483, three
customers): every first-film preview_check failed on
"overlays[N].scale: keyframe times must be strictly increasing." The stored
EDLs were valid; the proof window clipped a 1.2 s chip at 0.8670000001 s,
beside its 0.867 keyframe, and clip_anim appended the cut point as a second
0.867 keyframe.
"""
from schemas import clip_anim, validate_edl
from stitch import window_edl
from timeline import Timeline

# The customer's chip curve (project 6487, overlay cd.b02.chip), times only.
CHIP_TIMES = [0.0, 0.033, 0.067, 0.1, 0.133, 0.167, 0.2, 0.267, 0.333,
              0.367, 0.433, 0.5, 0.567, 0.667, 0.867, 1.167]
CHIP = [{"t": t, "v": round(0.4861 - 0.07 * t / 1.167, 4)}
        for t in CHIP_TIMES]


def _times(curve):
    return [k["t"] if isinstance(k, dict) else k.t for k in curve]


def test_clip_at_a_kept_keyframe_does_not_repeat_its_time():
    out = clip_anim(CHIP, 0.8670000001)
    times = _times(out)
    assert times == sorted(set(times))
    assert times[-1] == 0.867


def _edl(start, dur):
    return {
        "keep": [[0.0, 6.6], [8.6, 12.4], [14.6, 17.988]],
        "frame": {"mode": "crop", "ratio": "9:16"},
        "overlays": [{
            "id": "cd.b02.chip", "kind": "image", "x": 0.5, "y": 0.69,
            "start": start, "duration_s": dur, "z_index": 4,
            "asset_key": "fetched/6487/3f682eedd548.png", "scale": CHIP}],
    }


def _window(edl, a, b):
    edl = validate_edl(edl, 17.988).model_dump()
    tl = Timeline(edl["keep"], edl.get("inserts") or [],
                  edl.get("speed") or [])
    w = window_edl(edl, tl, a, b, keep_audio=True, fps=30.0,
                   render_fragment=True)
    validate_edl(w, 17.988, render_fragment=True)   # the job's own check
    return w


def test_proof_window_right_clip_validates():
    # The exact production window of job 141483.
    w = _window(_edl(1.33, 1.2), 0.863, 2.197)
    ov = w["overlays"][0]
    assert ov["duration_s"] == 0.867
    assert _times(ov["scale"])[-1] <= ov["duration_s"]


def test_proof_window_left_clip_moves_the_curve_clock():
    # A window starting 0.5 s into the chip shows the curve from its 0.5 s
    # value, not from its first keyframe.
    w = _window(_edl(1.0, 1.2), 1.5, 2.5)
    ov = w["overlays"][0]
    assert ov["start"] == 0.0
    first = ov["scale"][0]
    first_v = first["v"] if isinstance(first, dict) else first.v
    assert abs(first_v - CHIP[11]["v"]) < 1e-3     # the t=0.5 keyframe
    times = _times(ov["scale"])
    assert times == sorted(set(times)) and times[-1] <= ov["duration_s"]


def test_sound_inside_a_proof_window_never_rounds_past_its_end():
    """#2148 (job 141250): 'sfx[0].at 1.33 is past the end of the program
    (1.33s)'. A sound a few ms inside a proof window rounded to centiseconds
    onto the window's end and failed the proof. Sweep the class."""
    kept = 0
    for at_ms in range(1300, 1340):
        for w1_ms in range(1330, 1345):
            edl = validate_edl({"keep": [[0.0, 10.0]], "sfx": [{
                "id": "s1", "storage_key": "sfx/x.mp3",
                "at": at_ms / 1000}]}, 10.0).model_dump()
            tl = Timeline(edl["keep"], [], [])
            w = window_edl(edl, tl, 0.0, w1_ms / 1000 + 0.0004,
                           keep_audio=True, fps=30.0, render_fragment=True)
            if not w.get("sfx"):
                continue
            kept += 1
            out = validate_edl(w, 10.0, render_fragment=True)
            assert abs(out.sfx[0].at - at_ms / 1000) < 1 / 30   # within a frame
    assert kept > 400
