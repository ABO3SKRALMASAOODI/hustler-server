"""Flaws in the delivered Marketing batch of 17 Dec 2026 that fix-80 did not cover (rating:
.valmera/week-1120/delivery-ratings/marketing-1217/RATING.md), fixed at their source (offline: no model, no stack).

1. The before/after lasted one caption phrase (0.57-3.4 s) and then replayed inside the export 9-24 s later.
4. The showcase handed the Director no words ("no spoken words were supplied"): 0 devices in every film.
5/10. Film 01's stock pictures were uncredited when the export's edit list was lost; 05's Pexels render had no licence.
6. The sent bubble's right edge left the frame during the push (01, 02, 03, 05).
7. The watermark sat on the speaker's head (02-05); 02 played at -15.9 LUFS (true peak -4.9) after the finish's trim.
8. The website card landed mid-sentence, 2 s before the speaker's last word.
(2, 3, 9: the music engine, worker/tests/test_marketing_film_fixes_1219.py. 11: the product lane.)
"""
import os
import sys

from test_devices import EDL_B, EXPORT, LIB, UI, UPLOAD
from test_proof import P

D = P.D
FPS = 30
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "_shell"))


# ----------------------------------------------------------------- 1. the before/after held, never replayed

def test_film_04s_half_second_hook_is_held_for_the_opening_and_never_replays():
    # 04: caption_proof.hook was the single word "possibilities" (0.57 s); the export then started at its own 0 s
    hook, win = P.held_hook([6.10, 6.67], [0.0, 19.3], 26.0)
    assert hook[1] - hook[0] >= D.SPLIT_S - 1e-6
    assert win[0] >= hook[1] - 1e-6                     # the export starts where the hook stopped: no second showing
    assert win[1] - win[0] >= P.SHOWCASE_S[0] - 1e-6    # and still one whole thought
    # a hook near the export's end is pulled back to keep its length
    hook, _ = P.held_hook([24.9, 25.6], [0.0, 18.0], 26.0)
    assert hook[1] <= 26.0 and hook[1] - hook[0] >= D.SPLIT_S - 1e-6
    # a hook already held is kept as it was
    assert P.held_hook([3.0, 6.4], [6.4, 20.0], 26.0) == ([3.0, 6.4], [6.4, 20.0])


# ----------------------------------------------------------------- 4. the speaker's words reach the Director

def test_the_showcase_gives_the_director_the_speakers_own_words_where_the_export_plays():
    mk = D.showcase_marks([2.0, 5.4], [5.4, 20.0], 9, lead_f=3)
    words = [(6.4 + 0.4 * k, w) for k, w in enumerate("Satellites cross back and forth. They leave streaks of light over the asteroid.".split())]
    sp = P.showcase_spoken(words, [5.4, 20.0], mk)
    assert sp["words"] and sp["segments"] == ["Satellites cross back and forth.", "They leave streaks of light over the asteroid."]
    lead = mk["lead_f"] / FPS
    for w in sp["words"]:                                # only under the export full frame, on the voice's clock
        assert mk["push"][1] / FPS <= w["start"] + lead < mk["site"][0] / FPS
        assert w["end"] > w["start"]
    assert {w["seg"] for w in sp["words"]} == {0, 1}


# ----------------------------------------------------------------- 5/10. every stock picture credited

def test_a_lost_edit_list_still_credits_every_stock_picture_with_its_licence(tmp_path):
    rec = dict(journey=str(tmp_path / "rec" / "journey.json"),
               assets=[dict(storage_key="original/u.mp4", kind="original"),
                       dict(storage_key="fetched/sky.jpg", kind="image", meta=dict(provider="Pexels", author="A. Photographer",
                                                                                  page_url="https://www.pexels.com/photo/1")),
                       dict(storage_key="fetched/comet.jpg", kind="image", meta=dict(page_url="https://pixabay.com/photos/2"))])
    pics = P.export_pictures(rec, dict(edl_version=24))          # no snapshot, no live copy, no stack
    assert {p["asset"] for p in pics} == {"fetched/sky.jpg", "fetched/comet.jpg"}
    assert all(p["licence"] for p in pics)
    assert P.provider_licence("Pexels").startswith("Pexels License")
    assert P.provider_licence(None, "https://images.pexels.com/x.jpeg").startswith("Pexels License")
    assert P.provider_licence("someone", None) is None


# ----------------------------------------------------------------- 6. the bubble and the player whole

def test_the_sent_bubble_and_the_player_stay_whole_in_the_frame_during_the_push():
    typed = "Make it a vertical short with bold captions"
    ui = dict(UI, typing=[f"type_00_{k:02d}.png" for k in range(len(typed.split()) + 1)], bubble=[0.20, 0.26])
    l1, beats = D.showcase(upload=UPLOAD, export=EXPORT, edl_b=EDL_B, typed=typed, window=[0.0, 18.58], hook=[13.65, 16.45],
                           ui=ui, page=UI["site"], lib=LIB, lead_f=3)
    mk = beats["marks"]
    for iid in ("st.ui_sent", "st.player"):
        it = next(i for i in l1["items"] if i["id"] == iid)
        s = it["s"] if isinstance(it["s"], list) else [it["s"]] * (it["f"][1] - it["f"][0])
        # from the push on, the screen is at most the frame's width: nothing of its right edge is cut
        tail = s[max(mk["push"][0] - it["f"][0], 0):]
        assert tail and max(tail) <= D.SENT_S + 1e-6, f"{iid} at {max(tail)}x during the push"


# ----------------------------------------------------------------- 7. the mark clear of the speaker's head

def test_the_mark_moves_to_an_allowed_seat_when_its_slot_covers_a_head():
    import brand
    W, H = 1080, 1920
    seats = [("slot", dict(ink=[700, 240, 980, 330])), ("corner", dict(ink=[700, 115, 980, 205])), ("lower", dict(ink=[700, 336, 980, 426]))]
    head = [0.62, 0.19, 0.82, 0.30]                       # a face under the slot, its hair reaching into it
    name, _geo, shares = brand.seat_over_faces(seats, [[head]] * 10 + [None, []], W, H)
    assert shares["slot"] > brand.MARK_FACE_SHARE and name == "corner"
    name, _geo, _ = brand.seat_over_faces(seats, [[[0.1, 0.5, 0.3, 0.7]]] * 10, W, H)
    assert name == "slot"                                  # no head under it: the brand slot, as always


def test_a_trimmed_finish_gives_its_level_back_while_the_peak_holds(tmp_path, monkeypatch):
    import brand
    calls = []
    tps = iter([-0.5, -0.8, -4.9, -3.6, -3.5, -3.4])

    def run(cmd, **kw):
        open(cmd[-1], "wb").close()
        flt = cmd[cmd.index("-filter_complex") + 1]
        calls.append(float(flt.split("volume=")[1].split("dB")[0]))
        return None

    def levels(path):
        return dict(lufs=-14.0 + calls[-1], lra=5.0, true_peak_dbtp=next(tps))
    monkeypatch.setattr(brand.subprocess, "run", run)
    monkeypatch.setattr(brand, "encoded_levels", levels)
    out = str(tmp_path / "a.m4a")
    got = brand.encode_finish_audio("p.mp4", "t.wav", 100, 200, True, out)
    assert got["true_peak_dbtp"] <= -1.0
    assert got["lufs"] >= -14.3, f"the finish played {got['lufs']} LUFS after its trim ({calls})"


# ----------------------------------------------------------------- 8. the site after the last word

def test_the_site_lands_in_the_pause_after_the_speakers_last_word(monkeypatch):
    # the stretch ends inside the pause that follows his last word (19.0 s); the old card landed at 17.6 s, mid-sentence
    monkeypatch.setattr(P, "pauses", lambda path, lo, hi, min_s=0.15, below_db=28.0: [(12.2, 12.5), (19.0, 19.9)])
    over = P.site_handover(dict(file="/x/e.mp4"), [5.0, 19.25], D.SITE_OVER_S)
    assert 19.25 - over >= 19.0                           # after the last word
    assert over <= D.SITE_OVER_S
    monkeypatch.setattr(P, "pauses", lambda *a, **k: [])
    assert P.site_handover(dict(file="/x/e.mp4"), [5.0, 19.25], D.SITE_OVER_S) == 0.0
