"""Flaws in the delivered Marketing batch of 9-10 Dec 2026, fixed at their source (offline: no model, no stack, no render).

1. Music: all five showcases carried a funk loop. Their music step read no line of the speaker (lines: 0, no mood) and a
   brief that asked for "a steady modern beat (hip-hop or electronic)". The showcase now hands his words on the film's
   clock (l1_audio lines, read by music_film.lines_of) and a brief for editors: driven and inspiring.
3. Film 01, 3-5 s: the recorded Studio sat under a 72% dark veil while the sentence was typed: faded panels, grey text.
"""
from test_devices import EDL_B, EXPORT, LIB, TYPED, UI, UPLOAD
from test_proof import P

D, F = P.D, P.F
FPS = 30


def _showcase():
    return D.showcase(upload=UPLOAD, export=EXPORT, edl_b=EDL_B, typed=TYPED, window=[0.0, 18.58], hook=[13.65, 16.45],
                      ui=UI, page=UI["site"], lib=LIB, lead_f=3)


def test_the_recorded_studio_reads_at_its_own_contrast_while_the_sentence_is_typed():
    l1, beats = _showcase()
    f_t, f_send = beats["marks"]["typing"]
    screens = [it for it in l1["items"] if str(it["id"]).startswith("st.ui")]
    assert screens
    z_screen = max(it.get("z", 0) for it in screens)
    for it in l1["items"]:
        if it.get("pic") != "plate" or it.get("z", 0) <= z_screen or not (it["f"][0] < f_send and f_t < it["f"][1]):
            continue
        op = it.get("op", 1)
        peak = max(op) if isinstance(op, list) else float(op)
        area = (float(it.get("w") or 0)) * (float(it.get("h") or 0))
        # nothing dark laid over the product's screen while it is typed into (a small label pill may sit on it)
        assert not (peak > 0.2 and area > 0.1), f"{it['id']} veils the Studio at {peak:.2f} over {area:.2f} of the frame"


def test_the_showcase_music_reads_the_speakers_own_lines_on_the_films_clock():
    l1, beats = _showcase()
    mk = beats["marks"]
    hook, win = [13.65, 16.45], [0.0, 18.58]
    words = [(13.9, "Keep"), (14.2, "up"), (14.5, "this."), (2.0, "Light"), (2.4, "cannot"), (2.8, "escape."), (40.0, "outside")]
    lines = P.showcase_lines(words, hook, win, mk)
    lead = mk["lead_f"] / FPS
    # the split plays the export from hook[0] + lead on frame lead_f; the export stretch from win[0] on its first frame
    assert lines[0] == [round(lead + (13.9 - hook[0] - lead), 2), "Keep up this."]
    assert lines[1] == [round(mk["export"][0] / FPS + 2.0, 2), "Light cannot escape."]
    assert all("outside" not in t for _s, t in lines)                 # a word the film never plays is never read
    assert all(0 <= s < l1["dur_f"] / FPS for s, _t in lines)


def test_the_showcase_brief_asks_for_driven_inspiring_music_for_editors():
    brief = P.SHOWCASE_DIRECTION
    assert "editors" in brief and "inspiring" in brief and "driven" in brief
    assert "steady modern beat" not in brief and "hip-hop" not in brief
