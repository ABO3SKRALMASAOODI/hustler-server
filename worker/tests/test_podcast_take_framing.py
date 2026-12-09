"""The speaker fills the portrait frame and the crop follows his head; captions keep off his face; the source's own
marks stay out of the crop; the speaker stays in colour under a black-and-white finish (coherence round 4, Ghodsi)."""
from scene.palette.kit import item_box
from scene.text_layout import resolve, speaker_seats, smooth_track


def _track(x0s, t0=0.0, step=0.1, w=.22, y0=.13, h=.62):
    return [[round(t0 + i * step, 3), x, y0, x + w, y0 + h] for i, x in enumerate(x0s)]


def _meta(track, **kw):
    first = track[0]
    return dict(pw=1920, ph=1080, max_up=3.0, faces=[[first[1], first[2], first[3] - first[1], first[4] - first[2]]],
                track=track, **kw)


def test_the_portrait_crop_follows_a_moving_head_smoothly():
    # the head drifts from x .30 to .58 over 6 s, a portrait crop is 0.316 of the width
    xs = [.30 + .28 * i / 60 for i in range(61)]
    meta = _meta(_track(xs))
    w = (1080 / 1920) / (1920 / 1080)
    first = [.41 - w / 2, 0.0, .41 + w / 2, 1.0]          # the driver's framing, centred on the reference face
    shot = dict(k="shot", id="t", pic="main", f=[0, 180], src=[0.0, 6.0], crop=[list(first) for _ in range(180)])
    seats = speaker_seats(dict(frame=[1080, 1920], fps=30, items=[shot]), {"main": meta})
    centres = [(c[0] + c[2]) / 2 for c in shot["crop"]]
    assert centres[-1] - centres[0] > .2                   # the crop went with him
    for f, (l, t, r, b) in enumerate(shot["crop"]):
        assert abs((r - l) - w) < 1e-6                     # full height, never a window
        x = .30 + .28 * min(f / 30 / 6.0, 1.0)
        assert l <= x and x + .22 <= r + 1e-6             # his head whole in every frame
    steps = [abs(b - a) for a, b in zip(centres, centres[1:])]
    assert max(steps) < .01                                # no detector jitter in the camera
    assert all(0 <= seats[f][1] and seats[f][3] <= 1 for f in seats)


def test_smoothing_takes_out_jitter_not_motion():
    xs = [.40 + (.012 if i % 2 else -.012) for i in range(40)]
    smooth = smooth_track(_track(xs))
    assert max(abs(r[1] - .40) for r in smooth[4:-4]) < .004


def test_the_crop_leaves_the_corner_bug_out_and_keeps_the_head():
    # the head sits right of centre, the sponsor's mark in the bottom-right corner (presented by: Airwallex)
    xs = [.58] * 31
    bug = [.82, .87, .98, .97]
    meta = _meta(_track(xs), marks=[bug, [.01, .86, .05, .97]])
    w = (1080 / 1920) / (1920 / 1080)
    crop = [.69 - w / 2, 0.0, .69 + w / 2, 1.0]            # a framing that shows the mark
    shot = dict(k="shot", id="t", pic="main", f=[0, 90], src=[0.0, 3.0], crop=[list(crop) for _ in range(90)])
    speaker_seats(dict(frame=[1080, 1920], fps=30, items=[shot]), {"main": meta})
    for l, t, r, b in shot["crop"]:
        assert not (bug[0] < r and l < bug[2] and bug[1] < b and t < bug[3])
        assert l <= .58 and .80 <= r + 1e-6


def test_a_bug_with_no_room_beside_it_is_framed_out_from_below():
    xs = [.66] * 31                                         # the head touches the mark's column
    bug = [.80, .87, .98, .97]
    meta = _meta(_track(xs), marks=[bug])
    w = (1080 / 1920) / (1920 / 1080)
    crop = [.77 - w / 2, 0.0, .77 + w / 2, 1.0]
    shot = dict(k="shot", id="t", pic="main", f=[0, 60], src=[0.0, 2.0], crop=[list(crop) for _ in range(60)])
    speaker_seats(dict(frame=[1080, 1920], fps=30, items=[shot]), {"main": meta})
    for l, t, r, b in shot["crop"]:
        assert b <= bug[1] or r <= bug[0] or l >= bug[2]
        assert l <= .66 + .11 <= r                          # the face's centre stays in frame


def test_captions_keep_off_the_face_of_a_fitted_take_card():
    voice = {"cap": {"font": "InterDisplay-Bold.ttf", "px": 58}}
    meta = dict(pw=1920, ph=1080, faces=[[.40, .10, .22, .70]], max_up=3.0)
    card = dict(k="card", id="c", pic="main", f=[0, 60], x=.5, y=.5, w=1.0, h=.86, crop=[.29, 0, .66, 1],
                source_frame=True, src=[0, 2])
    cap = dict(k="word", id="w", t="so I actually think", v="cap", x=.5, y=.60, op=1, s=1, ink="#FFFFFF", f=[10, 40],
               role="cap", chunk="caption-40")
    scene = dict(frame=[1080, 1920], fps=30, voices=voice, items=[card, cap], workflow_text_layout=True)
    resolve(scene, {"main": meta})
    assert card["crop"] == [.29, 0, .66, 1]                # the card keeps its own composition
    face_bottom = .5 + (((.10 + .70) - 0) / 1 - .5) * .86
    for f in range(10, 40):
        ink = item_box(cap, voice, 1080, 1920, f)
        assert ink[1] >= face_bottom - 1e-6                # under the chin, never on the mouth


def test_a_black_and_white_finish_leaves_the_speaker_in_colour():
    from scene.palette import finish as fin
    take = dict(k="shot", id="t", pic="main", f=[0, 30], src=[0, 1], crop=[.3, 0, .62, 1])
    found = dict(k="shot", id="p", pic="v01", f=[30, 60], crop=[0, 0, 1, 1])
    l1 = dict(frame=[1080, 1920], fps=30, dur_f=60, items=[take, found])
    items, _ = fin.looked(l1, 0, 60, "m1", look="mono_silver")
    looks = {it["pic"]: it.get("look") for it in items if it.get("k") == "shot"}
    assert looks["main"] is None and looks["v01"] == "mono_silver"


def test_a_mono_scored_run_keeps_the_take_card_in_colour():
    from scene.palette import rhythm
    take = dict(k="card", id="c", pic="own:cut1", f=[0, 30], x=.5, y=.45, w=1, h=.7, source_frame=True, src=[0, 1])
    found = dict(k="shot", id="p", pic="v01", f=[0, 30], crop=[0, 0, 1, 1])
    other = dict(k="shot", id="q", pic="v02", f=[30, 60], crop=[0, 0, 1, 1])
    l1 = dict(frame=[1080, 1920], fps=30, dur_f=60, items=[found, take, other], documentary_cuts=[])
    patch = rhythm.scored_run(l1, dict(mono=True), 0, 60)
    treated = {it["pic"] for it in patch["items"] if (it.get("treat") or {}).get("mode") == "mono"}
    assert "own:cut1" not in treated and {"v01", "v02"} <= treated


def test_a_head_drifting_toward_a_mark_moves_the_crop_smoothly_and_never_cuts_the_head():
    # round 5 review: deciding per frame between a sideways move and a tighter crop jumped the crop 0.13 wide and
    # zoomed 11% in one frame as the head drifted from .68 to .70; and the tighter crop cut a head under a top bug
    xs = [.60 + .12 * i / 60 for i in range(61)]
    bug = [.80, .02, .97, .10]
    meta = _meta(_track(xs, y0=.06, h=.34), marks=[bug])
    w = (1080 / 1920) / (1920 / 1080)
    first = [.71 - w / 2, 0.0, .71 + w / 2, 1.0]
    shot = dict(k="shot", id="t", pic="main", f=[0, 180], src=[0.0, 6.0], crop=[list(first) for _ in range(180)])
    speaker_seats(dict(frame=[1080, 1920], fps=30, items=[shot]), {"main": meta})
    crops = shot["crop"]
    steps = [abs((b[0] + b[2]) - (a[0] + a[2])) / 2 for a, b in zip(crops, crops[1:])]
    widths = [c[2] - c[0] for c in crops]
    assert max(steps) < .01 and max(widths) - min(widths) < 1e-6
    for f, (l, t, r, b) in enumerate(crops):
        x = .60 + .12 * min(f / 30 / 6.0, 1.0)
        assert l <= x + 1e-6 and x + .22 <= r + 1e-6 and t <= .06 + 1e-6      # the head whole, its top included
