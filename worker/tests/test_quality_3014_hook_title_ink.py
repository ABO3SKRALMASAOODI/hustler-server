"""#3014 #3186 #2985 #3323 (p6865, 17 Dec 2026): the first cut's hook title on
an 18-minute French talk.

- 'DU COUP / MOI C'EST / A NICE': the grave of the A drew into the O above;
- the face check compared the template's two-line example with a three-line
  title twice its height, so the title covered his mouth, and the render's
  own finding was delivered unchanged;
- the title was the words heard first, not the scout's hook of the pick.
"""
import time
from types import SimpleNamespace

import first_cut
import hook_fit
import keepout
import motion_templates
import talk_craft

P6865 = {"y": 0.58, "exit": "blur", "font": "Anton", "size": 1.3,
         "text": "Du coup moi *c'est* à Nice", "align": "center", "color": "#FFFFFF",
         "scrim": 0.35, "accent": "#FFFFFF", "shadow": 0.55, "band_top": 0.0,
         "entrance": "cut", "base_size": 0.0, "treatment": "serif", "uppercase": True,
         "band_bottom": 0.0}


def test_the_estimate_is_the_copy_laid_out_not_the_example():
    spec = motion_templates.spec("hook_title")
    box = keepout.nominal_ink("hook_title", spec, P6865, frame=(1080, 1920))
    # Chromium (hook_title.html with the measured spacing) draws 0.388-0.770;
    # the old example row said 0.507-0.670
    assert abs(box[1] - 0.388) < 0.02 and abs(box[3] - 0.770) < 0.02
    lay = hook_fit.layout(P6865, 1080, 1920)
    assert lay["lines"] == 3 and abs(lay["type_px"] - 232.7) < 5


def test_a_marked_capital_line_is_spaced_and_counted():
    assert hook_fit._marked("à Nice", True)
    assert not hook_fit._marked("moi *c'est*", True)
    plain = dict(P6865, text="Du coup moi *c'est* a Nice")
    a = keepout.nominal_ink("hook_title", motion_templates.spec("hook_title"), P6865,
                            frame=(1080, 1920))
    b = keepout.nominal_ink("hook_title", motion_templates.spec("hook_title"), plain,
                            frame=(1080, 1920))
    assert a[3] - a[1] > b[3] - b[1]


def test_the_template_measures_ink_for_its_line_spacing():
    html = open(motion_templates.__file__.replace("motion_templates.py",
                                                  "motion/templates/hook_title.html")).read()
    assert "actualBoundingBoxAscent" in html and "inkSpace();" in html


def test_a_title_measured_on_the_face_moves_under_the_chin(monkeypatch):
    item = {"id": "mg1", "template": "hook_title", "start": 0.0, "end": 2.9,
            "params": dict(P6865)}
    edl = {"motion": [item]}
    ctx = SimpleNamespace(latest_edl=lambda: {"json": edl}, index={})
    monkeypatch.setattr(first_cut, "_head_and_chin", lambda *a: (0.21, 0.48))
    import motion_tools
    monkeypatch.setattr(motion_tools, "_canvas_size", lambda c, e: (1080, 1920))
    calls = []

    def run(c, steps, name, args, started):
        calls.append((name, args))
        return "Updated motion graphic"
    monkeypatch.setattr(first_cut, "_run", run)
    note = ("PICTURE QC: GRAPHIC ON THE FACE 0.6-1.5s: 'mg1' inks 100% of the "
            "speaker's mouth (its measured ink over the face measured on the source frame)")
    assert first_cut._clear_title_faces(ctx, [], note)
    name, args = calls[0]
    assert name == "set_motion_graphic" and args["id"] == "mg1"
    moved = dict(P6865, **args["params"])
    box = keepout.nominal_ink("hook_title", motion_templates.spec("hook_title"), moved,
                              frame=(1080, 1920))
    assert box[1] >= 0.48 + first_cut.TITLE_FACE_GAP - 0.006
    assert box[3] <= 0.86 + 0.006
    assert moved["size"] == moved["base_size"] and moved["size"] >= 1.3 * first_cut.TITLE_MIN_SIZE


def test_no_finding_no_change():
    ctx = SimpleNamespace(latest_edl=lambda: {"json": {"motion": []}})
    assert first_cut._clear_title_faces(ctx, [], "Rendered preview v16") is False


def test_the_scouts_hook_wins_over_the_words_heard_first():
    assert talk_craft.title_choice(("Du coup moi c'est à Nice", 2.6), True,
                                   "16 *ans* d'entraînement") == \
        ("16 *ans* d'entraînement", 3.0)


def test_a_hook_not_said_word_for_word_is_repaired_by_the_model(monkeypatch):
    words = "Du coup moi c'est Anis j'ai 30 ans ça fait seize ans que je m'entraîne".split()
    ctx = SimpleNamespace(index={"words": [{"w": w} for w in words], "language": "fr"},
                          first_cut_model="claude-haiku-5-5",
                          first_cut_hook_tried="16 *ans* d'entraînement")
    monkeypatch.setattr(first_cut.first_cut_models, "available", lambda m: True)
    asks = []

    def write(c, model, rows, spend, tried=None):
        asks.append(tried)
        return "seize *ans* que je m'entraîne"
    monkeypatch.setattr(first_cut, "_write_hook", write)
    rows = [{"id": "s9", "t0": 28.0, "t1": 31.0, "text": " ".join(words)}]
    hook = first_cut.span_hook(ctx, rows, {"usd": 0.0})
    assert hook == "seize *ans* que je m'entraîne"
    assert asks == ["16 *ans* d'entraînement"]


def test_no_model_keeps_the_old_fallback(monkeypatch):
    ctx = SimpleNamespace(index={}, first_cut_model=None)
    rows = [{"id": "s1", "t0": 0.0, "t1": 2.0, "text": "Rockets return to the pad."}]
    assert first_cut.span_hook(ctx, rows, {"usd": 0.0}) == first_cut._opening_hook(rows)
