"""p6855 (q1217): the chain's speech trim kept 0-4.5 s of a 9.9 s finished ad and left out its
crab reveal and its shop card. A short source's left-out ends come back when the source's own
cuts fall inside them; a raw take's uncut tail stays trimmed."""
import first_cut as fc


def test_the_ads_reveal_and_card_come_back():
    keep = [[0.0, 2.1], [2.4, 4.5]]
    assert fc.edited_edges(keep, 9.9, [5.5, 8.0]) == [[0.0, 2.1], [2.4, 9.9]]


def test_an_uncut_raw_tail_and_head_stay_trimmed():
    assert fc.edited_edges([[1.2, 14.0]], 16.5, [6.0]) is None       # the only cut is inside the kept span
    assert fc.edited_edges([[0.3, 9.0]], 9.5, [9.4]) is None          # the tail is shorter than a second


def test_an_edited_opening_comes_back():
    assert fc.edited_edges([[3.0, 12.0]], 12.0, [1.5]) == [[0.0, 12.0]]
