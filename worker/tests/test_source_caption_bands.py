from types import SimpleNamespace

from source_caption_bands import placement


def test_lower_caption_clears_original_text_until_its_patch_starts():
    band = {"x": .22, "y": .85, "w": .56, "h": .13, "first_s": 3., "last_s": 18.}
    ctx = SimpleNamespace(index={"video":{"width":960,"height":540}},
                          source_caption_bands=[band])
    cfg = {"style": {"position": "bottom", "anchor_y": .88}}
    edl = {"keep": [[0., 18.]], "patches": [{"regions": [dict(band, start=9.13, end=18.)]}]}
    places = placement(ctx, edl, cfg)
    assert len(places) == 1
    assert (places[0]["t0"], places[0]["t1"]) == (3., 9.13)
    assert places[0]["anchor_y"] < .85
    assert placement(ctx, edl, {"style": {"anchor_y": .25}}) == []
