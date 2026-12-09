"""The pacing driver's band keys for a family that cuts faster (valmera-stories, 14 Nov 2026): absent, the driver does
exactly what it did; "punch_first" lets the settle land on a picture's first framing on a stressed word, and
"ease_min_s" eases short framings with a 4-9% move."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scene import pace  # noqa: E402

FPS, W, H = 30.0, 1080, 1920


def _shots(n=12, length=15):
    out, f = [], 0
    for k in range(n):
        out.append({"id": f"s{k}", "f": [f, f + length], "pic": f"p{k}", "pw": 3000, "ph": 2000, "faces": [], "regions": []})
        f += length
    stress = [(s["f"][0] + d, 0.9) for s in out for d in (0, 7)]
    return out, stress


def _strip(items):
    return [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]


def test_absent_keys_change_nothing():
    shots, stress = _shots()
    a, la = pace.drive([dict(s) for s in shots], stress, FPS, (W, H), "story", seed=4)
    b, lb = pace.drive([dict(s) for s in shots], stress, FPS, (W, H), "story", seed=4, band={})
    assert _strip(a) == _strip(b) and la == lb
    assert la["eased"] == 0                                    # half-second framings: no eased move by default


def test_the_keys_punch_the_first_framing_and_ease_short_ones():
    shots, stress = _shots()
    _, log0 = pace.drive([dict(s) for s in shots], stress, FPS, (W, H), "story", seed=4)
    items, log = pace.drive([dict(s) for s in shots], stress, FPS, (W, H), "story", seed=4, band={"punch_first": True, "ease_min_s": 0.4})
    assert log["punches"] > log0["punches"] and log["eased"] > 0
    for it in items:
        to = (it.get("_kw") or {}).get("to")
        if to and it["f"][1] - it["f"][0] < int(1.1 * FPS):
            cw0 = it["_crop"][2] - it["_crop"][0]
            cw1 = to["crop"][2] - to["crop"][0]
            assert 0.03 <= cw0 / cw1 - 1 <= 0.095


def test_a_move_budget_holds_the_rolling_ten_seconds():
    """Round 2: band "moves_per_10s" (the references' 4.3) lets a punch, an eased move or a whip land only while the rolling
    10 s count is under it; without the key the output is exactly today's."""
    shots, stress = _shots(n=60, length=15)
    band = {"punch_first": True, "ease_min_s": 0.4}
    _, log0 = pace.drive([dict(s) for s in shots], stress, FPS, (W, H), "story", seed=4, band=band)
    items, log = pace.drive([dict(s) for s in shots], stress, FPS, (W, H), "story", seed=4, band=dict(band, moves_per_10s=4.3))
    moves = [m["f"][0] for m in log["moves"] if m.get("settle") or m.get("to")]
    moves += [it["f"][0] for it in items if it.get("shutter") == pace.WHIP_SHUTTER and it["f"][0] > 0]
    assert moves
    end = max(it["f"][1] for it in items)
    worst = max(sum(1 for m in moves if a <= m < a + 10 * FPS) for a in range(0, int(end), 5))
    assert worst <= 7 and log["punches"] + log["eased"] < log0["punches"] + log0["eased"]
    a, la = pace.drive([dict(s) for s in shots], stress, FPS, (W, H), "story", seed=4, band=band)
    assert la == log0                                     # without the key: exactly today's


def test_resolution_clamped_take_is_reported_as_a_hold():
    shot = dict(id="take", f=[0, 234], pic="main", pw=1280, ph=720,
                src=[0, 7.8], max_up=2.4,
                faces=[[.50767, .25742, .15596, .36195]])
    items, report = pace.drive([shot], [], FPS, (W, H), "podcast", seed=1114,
                              band=dict(motivated_frames=[60, 140, 205]))
    assert len({tuple(c) for c in items[0]["crop"]}) == 1
    assert report["eased"] == 0
    assert report["changes"] == [0]
    assert report["hold_max"] == 7.8
    assert len(report["clamped_moves"]) == 3


def test_resolved_take_retains_actual_eased_motion():
    shot = dict(id="take", f=[0, 234], pic="main", pw=3840, ph=2160,
                src=[0, 7.8], max_up=2.4,
                faces=[[.50767, .25742, .15596, .36195]])
    items, report = pace.drive([shot], [], FPS, (W, H), "podcast", seed=1114,
                              band=dict(motivated_frames=[60, 140, 205]))
    assert len({tuple(c) for c in items[0]["crop"]}) > 1
    assert report["eased"] > 0
    # 4-7% eases are movement inside one framing, not cuts (19 Nov rating); a take that holds one framing past the
    # band's `never` steps to a framing of its own (9 Dec, Raj Shamani 20: one angle for 25 s)
    assert report["hold_max"] < 7.8 and report["framings_per10"] > 1.28


def test_full_hd_recovered_source_supports_the_directed_moves_without_more_upscale():
    shot = dict(id="take",f=[0,234],pic="main",pw=1920,ph=1080,src=[0,7.8],max_up=2.4,
                faces=[[.50767,.25742,.15596,.36195]])
    items,report=pace.drive([shot],[],FPS,(W,H),"podcast",seed=1114,
                            band=dict(motivated_frames=[60,140,205]))
    from scene.motion import Cam
    cam=Cam(1920,1080,W/H,out_w=W,max_up=2.4)
    assert report['eased']==3
    assert all(cam.whole(c,shot['faces']) and cam.up(c)<=2.4*1.001 for c in items[0]['crop'])


def test_take_moves_of_the_judges_size_add_up_to_new_framings_and_drift_between():
    """19 Nov: one angle stood 17-22 s while the record said hold_max 2.9 s. With the judge's move size (band
    take_ease) the motivated moves make distinct framings, the holds are measured from those, and the take keeps a
    slow drift between moves (band take_drift)."""
    shot = dict(id="take", f=[0, 300], pic="main", pw=3840, ph=2160, src=[0, 10.0], max_up=3.0,
                faces=[[.50767, .25742, .15596, .36195]])
    band = dict(motivated_frames=[60, 140, 220], take_ease=(0.12, 0.20), take_drift=0.01)
    items, report = pace.drive([dict(shot)], [], FPS, (W, H), "podcast", seed=1114, band=band)
    assert report["eased"] == 3
    assert report["framings"] == [0, 60, 140, 220] and report["hold_max"] < 3.0
    assert items[0]["crop"][0] != items[0]["crop"][59]                    # it drifts before the first move


def test_take_face_h_sets_the_first_framing():
    """A punch-in framing (face_h 0.40) starts tighter than the medium (0.30): a distinct framing, a real cut-in."""
    from scene import motion
    base = dict(id="take", f=[0, 90], pic="main", pw=3840, ph=2160, src=[0, 3.0], max_up=3.0,
                faces=[[.45, .25, .08, .15]])
    a, _ = pace.drive([dict(base, face_h=0.30)], [], FPS, (W, H), "podcast", seed=1, band=dict(motivated_frames=[]))
    b, _ = pace.drive([dict(base, face_h=0.40)], [], FPS, (W, H), "podcast", seed=1, band=dict(motivated_frames=[]))
    ca, cb = a[0]["crop"][0], b[0]["crop"][0]
    assert pace.distinct(ca, cb) and (cb[2] - cb[0]) < (ca[2] - ca[0])
