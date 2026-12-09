"""The chain's screen camera keeps every printed line whole (p6622 round 8)."""
import first_cut_visual as fcv


def _sample(t, lines):
    return {"t": t, "text": [list(b) for b in lines]}


PAGE = [(0.24, 0.56, 0.76, 0.61), (0.24, 0.61, 0.75, 0.67), (0.25, 0.67, 0.75, 0.72)]


def test_window_that_cuts_page_lines_grows_to_hold_them():
    keep = [[100.0, 110.0]]
    samples = [_sample(101.0, PAGE), _sample(105.0, PAGE)]
    rect = [0.14, 0.40, 0.74, 1.0]                       # 1.675x, the round-8 hold
    keys = [{"t": 0.0, "rect": rect, "strength": 0.0},
            {"t": 1.0, "rect": rect, "strength": 0.675},
            {"t": 9.0, "rect": rect, "strength": 0.675}]
    out = fcv.whole_line_keys(keys, keep, samples)
    assert out[0] == keys[0]
    for key in out[1:]:
        x0, y0, x1, y1 = key["rect"]
        assert x0 <= 0.24 and x1 >= 0.76
        assert abs(key["strength"] - (1 / (x1 - x0) - 1)) < 0.01
        assert 0 <= y0 < y1 <= 1


def test_right_edge_window_becomes_whole_width_when_needed():
    keep = [[0.0, 5.0]]
    samples = [_sample(1.0, [(0.0, 0.3, 0.95, 0.35)])]
    keys = [{"t": 0.0, "rect": [0.55, 0.1, 1.0, 0.55], "strength": 1.2},
            {"t": 4.0, "rect": [0.55, 0.1, 1.0, 0.55], "strength": 1.2}]
    out = fcv.whole_line_keys(keys, keep, samples)
    assert all(k["rect"][0] == 0.0 and k["rect"][2] == 1.0 and k["strength"] == 0.0 for k in out)


def test_window_clear_of_lines_is_kept():
    keep = [[0.0, 5.0]]
    samples = [_sample(1.0, PAGE)]
    keys = [{"t": 0.0, "rect": [0.2, 0.0, 0.8, 0.5], "strength": 0.667},
            {"t": 4.0, "rect": [0.2, 0.0, 0.8, 0.5], "strength": 0.667}]
    assert fcv.whole_line_keys(keys, keep, samples) == keys


def test_lines_of_other_pieces_count_only_where_they_play():
    keep = [[0.0, 2.0], [50.0, 52.0]]
    samples = [_sample(51.0, PAGE)]
    keys = [{"t": 0.0, "rect": [0.14, 0.4, 0.74, 1.0], "strength": 0.675},
            {"t": 0.5, "rect": [0.14, 0.4, 0.74, 1.0], "strength": 0.675},
            {"t": 3.0, "rect": [0.14, 0.4, 0.74, 1.0], "strength": 0.675}]
    out = fcv.whole_line_keys(keys, keep, samples)
    assert out[0] == keys[0]            # program 0-0.5 plays source 0-0.5, far from the page sample
    assert out[2]["rect"][2] >= 0.76    # program 3 plays source 51
