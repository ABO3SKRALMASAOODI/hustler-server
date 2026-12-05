"""#2134 (p6572, render 45067): a held caption chunk ('this video') outlived
its time while 'me this' and 'isn't' drew in the same seat at 4.2-4.4 s.
A chunk ends where the next one starts in its seat."""
from score import lower


def _w(f0, f1, y):
    return {"f": [f0, f1], "y": y}


def test_a_held_chunk_ends_when_the_next_starts_in_its_seat():
    groups = {"b02.c1": {"b02.c1": [_w(93, 100, 0.56), _w(100, 112, 0.56)]},     # 'this video', held
              "b02.c2": {"b02.c2": [_w(100, 106, 0.56)]},                        # 'me this'
              "t1": {"t1": [_w(95, 110, 0.22)]}}                                 # a title, another seat
    seats = lower._chunk_seats(groups)
    assert lower._until_next_in_seat(seats, "b02.c1", 93, 112) == 100
    assert lower._until_next_in_seat(seats, "t1", 95, 110) == 110                # other seats are untouched
    assert lower._until_next_in_seat(seats, "b02.c2", 100, 106) == 106
