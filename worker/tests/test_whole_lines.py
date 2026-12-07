"""A crop never cuts a printed line at its edge (p6329, p6345, round 7)."""
from score.source_guard import whole_lines


def test_a_subtitle_wider_than_the_crop_grows_the_crop_in_its_own_shape():
    crop = [.40, 0., .72, 1.]                          # a 9:16 crop of a 16:9 source
    line = (.315, .848, .679, .904)                    # "Behind the work is critical thinking."
    got = whole_lines(crop, [line], .316)
    assert got[0] <= line[0] and got[2] >= line[2]
    assert abs((got[3] - got[1]) / (got[2] - got[0]) - 1. / .32) < 1e-6   # same shape as before
    assert got[1] < 0 and got[3] > 1                   # taller than the source: a window over its backdrop


def test_a_line_wider_than_the_source_takes_the_whole_width_and_small_print_never_moves_the_crop():
    got = whole_lines([.3, .2, .6, .8], [(.0, .5, 1.0, .55)], .5)
    assert got[0] == 0. and got[2] == 1.
    assert whole_lines([.3, .2, .6, .8], [(.55, .5, .7, .53)], .5) is None      # a logo, not a reading line
    assert whole_lines([.3, .2, .6, .8], [(.31, .5, .59, .55)], .5) is None     # already whole


def test_a_moving_crop_is_held_frame_by_frame():
    track = [[.3, .2, .6, .8], [.35, .2, .65, .8]]
    got = whole_lines(track, [(.33, .5, .62, .55)], .5)
    assert got[0] == track[0] or got[0][2] >= .62
    assert got[1][0] <= .33


def test_a_subtitle_measured_between_samples_still_holds_the_crop():
    """p6329: the index reads the frame every 1-2 s; a subtitle on screen between two samples was cut at 10.84 s."""
    from score.source_guard import reading_lines
    samples = [{"t": 21.5, "text": [[.06, .85, .92, .90]]}, {"t": 23.5, "text": [[.07, .34, .47, .41]]}]
    lines = reading_lines({}, samples, 22.25, 23.34)
    got = whole_lines([.25, -.4, .75, 1.4], lines, .316)
    assert got is not None and got[0] <= .06 and got[2] >= .92
