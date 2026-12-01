"""The reply's window share counts what the film shows (p6338, round 5c).

A full-frame cover cutaway carries the overlay default scale 0.4 in the EDL,
but render_edl fills the canvas with it. Counting it as the base pad_blur
picture told the customer 47% windowed when the decoded film showed 38%.
"""
from renderer import fitted_window_share

VIDEO = {"width": 3840, "height": 2160}


def _edl(overlays):
    return {"frame": {"mode": "pad_blur", "ratio": "9:16"}, "overlays": overlays,
            "effects": {"zooms": []}}


def test_a_cover_cutaway_with_the_default_scale_hides_the_window():
    cover = {"id": "ov.b04.s1", "fit": "cover", "scale": 0.4, "start": 0.0,
             "duration_s": 5.0, "source_crop": [0.3, 0, 0.62, 1]}
    share = fitted_window_share(_edl([cover]), VIDEO, 720, 1280, 25, 10.0)
    assert abs(share - 0.5) < 0.01


def test_a_translucent_cover_still_shows_the_window_under_it():
    cover = {"id": "ov.fade", "fit": "cover", "scale": 1.0, "opacity": 0.5,
             "start": 0.0, "duration_s": 5.0}
    assert fitted_window_share(_edl([cover]), VIDEO, 720, 1280, 25, 10.0) == 1.0


def test_a_source_blur_crop_that_fills_the_frame_is_not_a_window():
    crop = [0.5 - (9 / 16) * (2160 / 3840) / 2, 0, 0.5 + (9 / 16) * (2160 / 3840) / 2, 1]
    piece = {"id": "ov.b03.s0", "fit": "source_blur", "scale": 0.4, "start": 0.0,
             "duration_s": 10.0, "source_crop": crop}
    assert fitted_window_share(_edl([piece]), VIDEO, 720, 1280, 25, 10.0) == 0.0
