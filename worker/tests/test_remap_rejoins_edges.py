"""Picture layers that met before a remap meet after it (p6329 54.84 s, round 6)."""
from timeline import _rejoin_picture_edges


def test_a_camera_that_took_over_a_slide_starts_on_the_slides_last_frame_again():
    edl = {"overlays": [{"id": "ov.b12.s1", "start": 51.17, "duration_s": 3.67}],
           "effects": {"zooms": [{"id": "z.hold201.s0", "start": 54.85, "end": 56.11}]}}
    _rejoin_picture_edges(edl, [(("ov", "ov.b12.s1", "z"), ("zm", "z.hold201.s0", "a"))])
    assert edl["effects"]["zooms"][0]["start"] == 54.84 and edl["effects"]["zooms"][0]["end"] == 56.11


def test_layers_the_remap_moved_far_apart_are_left_where_it_put_them():
    edl = {"overlays": [{"id": "a", "start": 0.0, "duration_s": 2.0}, {"id": "b", "start": 3.0, "duration_s": 1.0}]}
    _rejoin_picture_edges(edl, [(("ov", "a", "z"), ("ov", "b", "a"))])
    assert edl["overlays"][1]["start"] == 3.0
