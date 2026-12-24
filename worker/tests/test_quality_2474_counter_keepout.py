"""#2474 (p6596, 5 Dec 2026): on a 16:9 talking head the counter's '80%' and '3-4' covered the
speaker's face for ~4 s each. Production's lanes cannot probe a composition, so the keep-out ran
on the template's estimated ink, and that estimate was measured on a 9:16 frame: counter.html
sizes its figure in pixels and clamps the block into its safe band, so on 1920x1080 the figure is
~1.8x taller as a share of the frame. The estimate said y 0.02-0.26 ("above the head"); the probe
of the same item draws y 0.10-0.57. The estimate is now made in pixels off portrait, and the
keep-out takes a spot that is clear by that estimate."""
from types import SimpleNamespace

import keepout
import motion_templates
import motion_tools
from schemas import default_edl

SPEC = motion_templates.spec("counter")
FACE = (0.4164, 0.2295, 0.5702, 0.5633)       # p6596's measured face at 451.5 s
# what motion_engine.probe draws for p6596's own items on 1920x1080 (measured 6 Dec)
REAL = {
    "ins_80": ({"value": "80%", "label": "успеха в трейдинге", "style": "count", "y": 0.14,
                "size": 0.95, "label_pos": "below"}, (0.285, 0.099, 0.715, 0.566)),
    "ins_years_3_4": ({"value": "3–4", "label": "года, прежде чем начнёт получаться",
                       "style": "count", "y": 0.73, "size": 1.0, "label_pos": "below"},
                      (0.093, 0.461, 0.907, 0.934)),
}


def test_landscape_estimate_follows_the_rendered_height():
    for params, real in REAL.values():
        est = keepout.nominal_ink("counter", SPEC, params, frame=(1920, 1080))
        assert abs((est[3] - est[1]) - (real[3] - real[1])) < 0.08, (est, real)
        assert abs(est[1] - real[1]) < 0.06 and abs(est[3] - real[3]) < 0.06, (est, real)
    # the 80% block the old estimate put "above the head" reaches the face
    est = keepout.nominal_ink("counter", SPEC, REAL["ins_80"][0], frame=(1920, 1080))
    assert keepout.inter(est, FACE) > 0


def test_portrait_estimates_are_unchanged():
    for params, _real in REAL.values():
        y = params["y"]
        old = keepout._counter_ink(params, y, params["size"])
        new = keepout.nominal_ink("counter", SPEC, params, frame=(1080, 1920))
        assert abs((new[3] - new[1]) - (old[3] - old[1])) < 1e-9


def _scene(params):
    edl = default_edl(900)
    index = {"video": {"width": 1920, "height": 1080}}
    item = dict(id="c", template="counter", start=451.5, end=455.5,
                params=motion_templates.check_params("counter", params))
    return edl, SimpleNamespace(index=index, has_main_video=True), item


def test_keep_out_seats_the_counter_off_the_face(monkeypatch):
    monkeypatch.setattr(motion_tools, "_canvas_size", lambda *a: (1920, 1080))
    monkeypatch.setattr(motion_tools, "_face_measure", lambda *a: None)
    track = [(451.5 + 0.1 * i, [FACE]) for i in range(41)]
    monkeypatch.setattr(keepout, "face_track", lambda *a, **k: track)
    for params in ({"value": "80%", "label": "успеха в трейдинге", "style": "count"},
                   {"value": "3–4", "label": "года, прежде чем начнёт получаться",
                    "label_pos": "below", "style": "count", "y": 0.3}):
        edl, ctx, item = _scene(params)
        note, _ = motion_tools._keep_out_estimated(ctx, edl, item)
        assert "KEEP-OUT" in note, note
        box = keepout.nominal_ink("counter", SPEC, item["params"], frame=(1920, 1080))
        assert not keepout.assess(box, track)["hit"], (item["params"], box)


def test_landscape_cards_are_estimated_at_their_rendered_height():
    # p6596's ratio card (bar_compare at y 0.765) draws y 0.06-0.94 on 1920x1080; the estimate
    # was 0.56-0.97 and the keep-out called it clear of the face
    spec = motion_templates.spec("bar_compare")
    params = motion_templates.check_params("bar_compare", {
        "rows": [{"label": "По сценарию", "value": 90}, {"label": "Против", "value": 10}],
        "title": "Соотношение рисков", "orientation": "horizontal", "y": 0.765})
    est = keepout.nominal_ink("bar_compare", spec, params, frame=(1920, 1080))
    real = (0.119, 0.059, 0.881, 0.941)
    assert est[3] - est[1] > 0.8 and keepout.inter(est, FACE) > 0
    assert keepout.inter(est, real) / ((real[2] - real[0]) * (real[3] - real[1])) > 0.8
    # portrait unchanged
    assert keepout.nominal_ink("bar_compare", spec, params, frame=(1080, 1920)) == \
        keepout._nominal_ink("bar_compare", spec, params, frame=(1080, 1920))
