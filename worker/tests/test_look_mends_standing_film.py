"""p6770 (#2983): the last look named the end title unreadable, the verdict was "film", nothing was mended, and
the reply announced a title nobody could see. A standing film keeps every device and has its named type mended."""
from types import SimpleNamespace

from score import film


def _comp():
    return SimpleNamespace(l1={"items": [{"id": "b06.big.0", "k": "word", "role": "big", "_g": "b06.big"},
                                         {"id": "b02.s0", "k": "shot", "_g": "b02.s0"}]})


def test_a_standing_film_has_its_named_type_mended_and_nothing_cut():
    v = {"pairs": 6, "upload": 1, "remove": ["b06.big", "b02.s0"], "why": ["Small subline is unreadable"]}
    mends, cuts = film.look_repairs(_comp(), v, "film")
    assert "b06.big" in mends and cuts == []


def test_a_cut_film_still_loses_what_nothing_explains():
    v = {"pairs": 6, "upload": 3, "remove": ["b06.big", "b02.s0"], "why": []}
    mends, cuts = film.look_repairs(_comp(), v, "cut")
    assert "b06.big" in mends and cuts == ["b02.s0"]
