"""Device renders of the Raj Shamani delivery (9 Dec 2026, rubric v3 cause 3), fixed at their source.

- colour_bloom: the Director wrote ``hold`` as a count (12, 6, 1.0) and the device read it as a share of the span, so the
  grey outlasted the span (``pd_kb0.th: 1081 values for 90 frames``) and the colour never came back: grey-cyan skin and
  blue lips in 12, 16 and 21.
- type_run: a list said with words between its items was found only by its first word, the other pages landed 3 frames
  apart, and the last page (ASTROLOGY) held 14.6 s with the captions off (13).
"""
import pytest

from scene import palette
from scene.palette import colour as PC
from scene.palette import kit as K
from scene.plan import eligible

FPS, W, H = 30, 540, 960
try:
    import uharfbuzz  # noqa: F401
    HB = True
except Exception:      # noqa: BLE001
    HB = False


def scene(dur=600, said=None):
    items = [{"id": "s0", "k": "shot", "f": [0, dur], "pic": "plate", "c": "#303030"}]
    for i, (w, on, off, seg) in enumerate(said or []):
        items.append({"id": f"c{i:02d}", "k": "word", "f": [on, min(off + 8, dur)], "t": w, "v": "cap", "x": 0.3, "y": 0.78,
                      "ink": "#FFFFFF", "role": "cap", "on": on, "z": 5})
    return {"l1": 1, "sid": "t", "seed": 7, "fps": FPS, "frame": [W, H], "dur_f": dur, "assets": {}, "spine": [],
            "said": said or [], "voices": {"cap": {"font": "InterDisplay-Bold.ttf", "px": 30, "track": 0}},
            "film": {}, "items": items, "sound": []}


class _Sense:
    l1 = None
    lum = []

    def hue(self, pic, t):
        return "#22E4FF"


@pytest.mark.parametrize("hold,n", [(12, 90), (6, 17), (1.0, 42), (0.35, 90), (20, 53)])
def test_colour_bloom_reads_hold_in_its_unit_and_ends_in_full_colour(hold, n):
    l1 = scene()
    got = PC.bloom(l1, "/nonexistent", {"id": "kb", "f": [100, 100 + n], "hold": hold}, _Sense())
    it = got["items"][0]
    th = it["th"]
    assert it["f"] == [100, 100 + n]
    assert len(th) == n                                  # one value a frame: 1081 for 90 shipped in film 12
    grey = sum(1 for v in th if v <= 0.06 + 1e-9)
    assert 1 <= grey <= int(0.6 * n) + 1                 # the grey holds, then the colour comes back inside the span
    assert th[-1] == pytest.approx(PC.FULL)              # it ends on every hue kept: the picture's own colour
    assert all(b >= a - 1e-9 for a, b in zip(th, th[1:]))


RAJ = ("the five categories which get the views we do not do horror then sex and erotic talk then devotional "
       "songs then entertainment and gossip and astrology my guess is it is the same everywhere").split()


@pytest.mark.skipif(not HB, reason="uharfbuzz is not installed")
def test_a_type_run_list_lands_each_page_on_its_own_spoken_word_and_gives_the_take_back():
    said = [[w, 20 + 12 * i, 20 + 12 * i + 10, 0] for i, w in enumerate(RAJ)]
    at = {w: f for w, f, _, _ in said}
    l1 = scene(dur=600, said=said)
    pages = ["HORROR", "SEX", "DEVOTION", "ENTERTAINMENT", "ASTROLOGY"]
    out, log = palette.apply(l1, "/nonexistent", [{"dev": "type_run", "id": "tr", "f": [at["horror"], 560],
                                                   "args": {"words": pages}}])
    ok, why = eligible(out)
    assert ok, why
    row = next(r for r in log if r["id"] == "tr")
    assert row["done"] and row["landed"] == "type_run"
    words = sorted((i for i in out["items"] if str(i["id"]).startswith("tr.w")), key=lambda i: i["f"][0])
    lands = [w["f"][0] for w in words]
    assert lands[1:] == [at["sex"], at["devotional"], at["entertainment"], at["astrology"]]   # each on its own word
    last_end = words[-1]["f"][1]
    assert last_end - at["astrology"] <= round(1.2 * FPS)          # the last page holds a beat, never the stretch
    back = [c for c in out["items"] if c.get("role") == "cap" and c["f"][0] >= last_end]
    assert back                                                    # the captions come back after the run


def test_times_spreads_unsaid_words_over_the_span_not_three_frames_apart():
    l1 = scene(said=[["alpha", 10, 15, 0]])
    ts = K.times(l1, "alpha beta gamma delta", 10, 130, [("alpha", 10)])
    assert ts[0] == 10
    assert min(b - a for a, b in zip(ts, ts[1:])) >= 20


# -------------------------------------------------- negatives: the words over them print in the negative's polarity

def test_words_over_a_held_negative_turn_to_the_negatives_polarity_for_exactly_its_frames():
    l1 = scene(dur=120, said=[["gone", 10, 32, 0]])
    cap = next(i for i in l1["items"] if i.get("role") == "cap")
    cap["f"] = [10, 40]
    l1["items"].append({"id": "nh", "k": "flash", "f": [20, 30], "mode": "neg", "a": 1.0})
    l1["items"].append({"id": "blink", "k": "flash", "f": [60, 62], "mode": "neg", "a": 1.0})   # a 2-frame flip: punctuation
    big = dict(cap, id="big", role="big", t="GONE", y=.4)
    l1["items"].append(big)
    out, flipped = palette.polarity_ink(l1)
    pieces = sorted((i for i in out["items"] if i.get("k") == "word" and i.get("role") == "big"), key=lambda i: i["f"][0])
    assert [(p["f"], K.lum(p["ink"]) > 0.5) for p in pieces] == [([10, 20], True), ([20, 30], False), ([30, 40], True)]
    # the caption keeps the film's one caption ink and stands on a dark plate over the negative (19 Dec, Raj 13)
    caps = sorted((i for i in out["items"] if i.get("k") == "word" and i.get("role") == "cap"), key=lambda i: i["f"][0])
    assert [(p["f"], K.lum(p["ink"]) > 0.5, p.get("backplate")) for p in caps] == [
        ([10, 20], True, None), ([20, 30], True, K.DARK), ([30, 40], True, None)]
    assert sorted(flipped.values()) == [[20, 30], [20, 30]]
    ok, why = eligible(out)
    assert ok, why


def test_a_negative_over_a_negative_is_positive_and_keeps_the_ink():
    l1 = scene(dur=120, said=[["gone", 10, 32, 0]])
    l1["items"] += [{"id": "a", "k": "flash", "f": [0, 60], "mode": "neg", "a": 1.0},
                    {"id": "b", "k": "flash", "f": [0, 60], "mode": "neg", "a": 1.0}]
    out, flipped = palette.polarity_ink(l1)
    assert not flipped


# -------------------------------------------------- highlight bars are their word's

@pytest.mark.skipif(not HB, reason="uharfbuzz is not installed")
@pytest.mark.parametrize("style", ["marker", "box", "under"])
def test_a_highlight_bar_follows_its_word_through_the_layout_and_leaves_when_it_does(style):
    from scene import text_layout
    said = [["one", 10, 16, 0], ["point", 16, 22, 0], ["six", 22, 28, 0], ["billion", 28, 36, 0]]
    l1 = scene(dur=120, said=said)
    l1["items"] = [i for i in l1["items"] if i.get("role") != "cap"]
    l1["items"].append({"id": "line", "k": "word", "f": [10, 90], "t": "one point six billion views", "v": "cap", "x": 0.2,
                        "y": 0.55, "ink": "#FFFFFF", "role": "cap", "on": 10, "z": 5})
    out, log = palette.apply(l1, "/nonexistent", [{"dev": "highlight", "id": "hl", "f": 22, "t": "six billion",
                                                   "style": style, "c": "#F2C14E"}])
    row = next(r for r in log if r["id"] == "hl")
    assert row["done"] and row["landed"] == "highlight", row
    bar = next(i for i in out["items"] if i["id"] == "hl.hl")
    hosts = {i["id"]: i for i in out["items"] if i.get("k") == "word"}
    assert bar.get("underline_for") in hosts                       # every style's bar is tied to a word in the scene
    marks = text_layout.marks_of(out)
    assert [m[0]["id"] for m in marks] == ["hl.hl"]
    host = hosts[bar["underline_for"]]
    lo, hi = bar["f"]
    host["y"] = (host["y"][0] if isinstance(host["y"], list) else host["y"]) + 0.2     # the layout seats the caption lower
    host["op"] = [1.0] * (host["f"][1] - host["f"][0])
    gone = min(max(lo, host["f"][0]) + 3, hi - 1)
    host["op"][gone - host["f"][0]] = 0.0                          # and gives one frame of the word to another copy
    text_layout.carry_marks(marks, out["voices"], W, H)
    from scene.plan import A, AR
    for f in range(max(lo, host["f"][0]), hi):
        ink = K.item_box(host, out["voices"], W, H, f)
        r = AR(bar["rect"], f, lo)
        assert r[1] < ink[3] + 0.02 and r[3] > ink[1] - 0.02, (f, r, ink)       # the bar stands on the word, where it now is
    assert A(bar["a"], gone, lo) == 0.0                                    # never an empty bar


def test_a_held_negative_over_the_take_is_a_beat():
    from scene.palette import punct
    l1 = scene(dur=300)
    l1["items"] = [{"id": "take", "k": "shot", "f": [0, 300], "pic": "main", "src": [0, 10]}]
    l1["assets"] = {"main": {"kind": "video", "path": "take.mp4", "w": 1080, "h": 1920}}

    class S(_Sense):
        lum = []

        def shots(self):
            return l1["items"]

        def is_take(self, sh):
            return sh.get("pic") == "main"

        def on_cut(self, f, reach=6):
            return f

        def spaced(self, f, gap, reach=0):
            return f

        def negative(self, a, b):
            return [False] * (b - a)
    got = punct.neg_hold(l1, "/nonexistent", {"id": "nh", "f": [100, 160]}, S())
    it = got["items"][0]
    assert it["f"][1] - it["f"][0] <= round(punct.NEG_HOLD_TAKE_S * FPS)


# -------------------------------------------------- every device measured on the drawn frames, and repaired

def _film(path, frames, fps=FPS):
    import subprocess
    from scene.palette.verify import ff
    h, w = frames[0].shape[:2]
    p = subprocess.run([ff(), "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
                        "-i", "-", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "12", path],
                       input=b"".join(f.tobytes() for f in frames), capture_output=True)
    assert p.returncode == 0, p.stderr[-400:]
    return path


@pytest.mark.skipif(not HB, reason="uharfbuzz is not installed")
def test_a_frozen_page_with_unreadable_type_is_found_and_its_repair_named(tmp_path):
    import numpy as np
    from scene.palette import verify as V
    frames = [np.full((480, 270, 3), 250, np.uint8) for _ in range(90)]          # a white page, held, white type on it
    film = _film(str(tmp_path / "f.mp4"), frames)
    l1 = scene(dur=90)
    l1["frame"] = [270, 480]
    l1["items"].append({"id": "tr.w0", "k": "word", "f": [0, 90], "t": "ASTROLOGY", "v": "cap", "x": 0.1, "y": 0.5,
                        "ink": "#FFFFFF", "role": "graphic", "on": 0, "z": 8})
    log = [{"id": "tr", "dev": "type_run", "done": True, "landed": "type_run", "f": [0, 90]}]
    got = V.verify(film, l1, log)
    checks = {x["check"] for x in got["failures"]}
    assert {"frozen", "contrast"} <= checks, got["failures"]
    rep = next(r for r in got["repairs"] if r["id"] == "tr")
    assert rep["repair"].get("set", {}).get("f", [0, 90])[1] < 90 or rep["repair"].get("dev")
    asks, applied = V.apply_repairs([{"dev": "type_run", "id": "tr", "f": [0, 90], "args": {"words": ["ASTROLOGY"]}}], got["repairs"])
    assert asks[0]["id"] == "tr" and asks[0]["repaired"] and applied


def test_a_moving_picture_is_not_frozen_and_a_readable_word_passes(tmp_path):
    import numpy as np
    from scene.palette import verify as V
    rng = np.random.RandomState(3)
    frames = [(rng.rand(480, 270, 3) * 60 + 20).astype(np.uint8) for _ in range(60)]   # a dark moving picture
    film = _film(str(tmp_path / "m.mp4"), frames)
    g, fps = V.small_frames(film)
    assert V.frozen(g, fps, 0, 60) is None
    img = frames[30]
    assert V.word_contrast(img, [0.1, 0.4, 0.9, 0.6], "#FFFFFF") > 3.0
    assert V.word_contrast(np.full_like(img, 245), [0.1, 0.4, 0.9, 0.6], "#FFFFFF") < V.CONTRAST_MIN


def test_skin_turned_cyan_is_measured_and_natural_skin_is_not():
    import numpy as np
    from scene.palette import verify as V
    face = np.zeros((200, 200, 3), np.uint8)
    face[:] = (200, 150, 120)                                          # skin
    assert V.skin(face, (40, 40, 120, 120))["blue"] == 0.0
    face[:] = (110, 170, 185)                                          # the cyan cast colour_bloom left on 12, 16, 21
    assert V.skin(face, (40, 40, 120, 120))["blue"] > V.BLUE_SKIN


def test_a_grid_with_a_blank_tile_is_repaired_to_the_pictures_it_has(tmp_path):
    import numpy as np
    from scene.palette import verify as V
    rng = np.random.RandomState(5)
    frames = []
    for _ in range(40):
        f = np.full((480, 270, 3), 20, np.uint8)
        f[24:228, 8:131] = (rng.rand(204, 123, 3) * 200).astype(np.uint8)      # tile 0 drawn; tile 1 (right) left flat
        frames.append(f)
    film = _film(str(tmp_path / "g.mp4"), frames)
    l1 = scene(dur=40)
    l1["frame"] = [270, 480]
    for i, x in enumerate((0.25, 0.75)):
        l1["items"].append({"id": f"gr.t{i}", "k": "card", "f": [0, 40], "pic": f"p{i}", "x": x, "y": 0.27, "w": 0.45,
                            "h": 0.42, "s": 1, "op": 1, "z": 2 + i})
    got = V.verify(film, l1, [{"id": "gr", "dev": "grid", "done": True, "landed": "grid", "f": [0, 40]}])
    fail = [x for x in got["failures"] if x["check"] == "grid"]
    assert fail and "1 empty" in fail[0]["detail"]


def test_a_phrase_caption_gives_its_frames_to_the_display_word_that_reads_it():
    l1 = scene(dur=120)
    l1["items"].append({"id": "cap7", "k": "word", "f": [10, 70], "t": "which is relatable to you,", "v": "cap", "x": 0.2,
                        "y": 0.8, "ink": "#FFFFFF", "role": "cap", "on": 10, "z": 5})
    patch = {"items": [{"id": "rel.w", "k": "word", "f": [30, 60], "t": "RELATABLE", "v": "cap", "x": 0.2, "y": 0.1,
                        "ink": "#FFFFFF", "role": "big", "on": 30, "z": 8}]}
    l1["items"] += patch["items"]
    out = palette.share_word_time(l1, patch, {"rel.w"})
    caps = sorted((i for i in out["items"] if i.get("role") == "cap"), key=lambda i: i["f"][0])
    assert [c["f"] for c in caps] == [[10, 30], [60, 70]]          # one text layer owns the word while it stands


def test_grid_tiles_never_outnumber_its_pictures_and_it_stands_full_within_a_second(tmp_path):
    from scene.palette import layout as PL

    from scene.palette.picks import Pic
    pics = [Pic("p0", "p0.png", "image", 640, 360, 0), Pic("p1", "p1.png", "image", 640, 360, 0)]
    l1 = scene(dur=300)
    orig = PL.K.pictures
    PL.K.pictures = lambda *a, **k: pics
    try:
        got = PL.grid(l1, str(tmp_path), {"dev": "grid", "id": "gr", "f": [40, 280], "rows": 2, "cols": 3})
    finally:
        PL.K.pictures = orig
    tiles = [i for i in got["items"] if str(i["id"]).startswith("gr.t")]
    assert len(tiles) == 2 and {t["pic"] for t in tiles} == {"p0", "p1"}   # a 2x3 asked with two pictures: two tiles
    assert max(t["f"][0] for t in tiles) - 40 <= FPS                          # all landed within a second


def test_many_sampled_frames_are_read_in_parts(tmp_path):
    import numpy as np
    from scene.palette import verify as V
    frames = [np.full((96, 54, 3), (i * 2) % 250, np.uint8) for i in range(150)]
    film = _film(str(tmp_path / "long.mp4"), frames)
    got = V.sample_frames(film, list(range(0, 150, 1)), w=54, h=96)
    assert len(got) == 150 and abs(float(got[100].mean()) - 200) < 6


@pytest.mark.skipif(not HB, reason="uharfbuzz is not installed")
def test_a_devices_own_word_is_read_once_landed_and_mended_by_its_ink(tmp_path):
    import numpy as np
    from scene.palette import verify as V
    frames = []
    for i in range(60):
        f = np.full((480, 270, 3), 235, np.uint8)            # a bright picture under a light word: unreadable once landed
        frames.append(f)
    for i in range(60):
        frames[i] = frames[i] + np.uint8(i % 2)              # the picture moves a little: nothing is frozen
    film = _film(str(tmp_path / "v.mp4"), frames)
    l1 = scene(dur=60)
    l1["frame"] = [270, 480]
    l1["items"].append({"id": "dr2.w", "k": "word", "f": [10, 60], "t": "RAJ", "v": "cap", "x": 0.3, "y": 0.5,
                        "ink": "#F6F1E7", "role": "graphic", "on": 10, "z": 8})
    got = V.verify(film, l1, [{"id": "dr2", "dev": "verb", "done": True, "landed": "verb", "f": [10, 12]}])
    con = [c for d in got["devices"] for c in d.get("contrast") or [] if c["own"]]
    assert con and all(c["f"] >= 10 + V.SETTLE_F for c in con)           # never read on its entrance frames
    rep = next(r for r in got["repairs"] if r["id"] == "dr2")
    assert rep["repair"] == {"set": {"ink": V.DARK_INK}}                    # mended, not kept as it was
    asks, applied = V.apply_repairs([{"dev": "verb", "id": "dr2", "at": 10, "args": {"t": "RAJ"}}], got["repairs"])
    assert asks[0]["args"]["ink"] == V.DARK_INK and not applied[0].get("kept")


@pytest.mark.skipif(not HB, reason="uharfbuzz is not installed")
def test_a_two_frame_hit_of_a_word_is_not_read_as_a_line(tmp_path):
    import numpy as np
    from scene.palette import verify as V
    frames = [np.full((480, 270, 3), 30 + (i % 2), np.uint8) for i in range(60)]
    frames[12][:] = 250; frames[13][:] = 250                  # the verb's hit: the word grown into a white block
    film = _film(str(tmp_path / "h.mp4"), frames)
    l1 = scene(dur=60)
    l1["frame"] = [270, 480]
    l1["items"] += [{"id": "dr2.v0h", "k": "word", "f": [12, 14], "t": "RAJ", "v": "cap", "x": 0.3, "y": 0.5, "ink": "#FFFFFF",
                     "role": "big", "on": 12, "z": 8},
                    {"id": "dr2.v0", "k": "word", "f": [14, 60], "t": "RAJ", "v": "cap", "x": 0.3, "y": 0.5, "ink": "#F2C14E",
                     "role": "big", "on": 14, "z": 8}]
    got = V.verify(film, l1, [{"id": "dr2", "dev": "verb", "done": True, "landed": "verb", "f": [12, 14]}])
    assert not [x for x in got["failures"] if x["check"] == "contrast"], got["failures"]
