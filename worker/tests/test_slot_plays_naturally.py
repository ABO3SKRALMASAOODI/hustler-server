"""p6844 #3177: a picture slot never plays the upload slower than RATE_FLOOR (15 Dec 2026)."""
from score.lower import RATE_FLOOR, natural_range


def test_short_range_reads_on_at_a_natural_speed():
    t0, t1 = natural_range(13.2, 13.4, 1.13)               # was rate 0.177
    assert t0 == 13.2 and abs((t1 - t0) / 1.13 - RATE_FLOOR) < 1e-9


def test_at_the_uploads_end_it_reads_back():
    t0, t1 = natural_range(23.9, 24.0, 1.0, src_dur=24.0)
    assert t1 == 24.0 and abs((t1 - t0) - RATE_FLOOR) < 1e-9


def test_authored_speeds_stay():
    assert natural_range(2.0, 3.0, 1.0) == (2.0, 3.0)
    assert natural_range(2.0, 2.6, 1.0) == (2.0, 2.6)       # 0.6x is a chosen slow motion
