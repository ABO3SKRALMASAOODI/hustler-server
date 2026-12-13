"""p6782 (#1898): the follow camera on a portrait full-body dance clip cut the dancer's head (9.4 s) and left her
half out of frame (20.6 s). Each window keeps the subject's own ends inside it."""
import short_clip


def _inside(rect, box, pad=0.0):
    return rect[0] <= box[0] + 1e-6 and rect[1] <= box[1] + 1e-6 and rect[2] >= box[2] - 1e-6 and rect[3] >= box[3] - 1e-6


def test_a_whole_body_in_frame_is_never_cut_by_the_follow():
    boxes = [(t, b) for t, b in [(0.0, (0.30, 0.06, 0.72, 0.94)), (9.0, (0.40, 0.05, 0.85, 0.93)),
                                 (20.0, (0.05, 0.08, 0.50, 0.95)), (30.0, (0.32, 0.06, 0.74, 0.94))]]
    keys = short_clip.keyframes(boxes, 40.0, step_s=40.0 / 6, max_dz=0.15, least_z=1.2)
    for k in keys:
        box = short_clip._at(sorted(boxes), k["t"])
        assert _inside(k["rect"], box), (k, box)


def test_a_small_subject_still_gets_its_push():
    boxes = [(t, (0.42, 0.40, 0.58, 0.62)) for t in (0.0, 4.0, 8.0, 12.0)]
    keys = short_clip.keyframes(boxes, 12.0)
    assert max(k["strength"] for k in keys) > 0.4
    for k in keys:
        assert _inside(k["rect"], (0.42, 0.40, 0.58, 0.62))


def test_a_subject_cut_by_the_frame_edge_may_still_be_pushed():
    boxes = [(t, (0.0, 0.1, 1.0, 1.0)) for t in (5.0, 15.0, 25.0, 35.0, 45.0)]
    keys = short_clip.keyframes(boxes, 51.0, step_s=51.0 / 6, max_dz=0.15, least_z=1.2)
    assert keys and max(k["strength"] for k in keys) >= 0.2
    assert all(k["rect"][1] <= 0.1 - short_clip.WHOLE_PAD + 1e-6 or k["strength"] == 0.0 for k in keys)
