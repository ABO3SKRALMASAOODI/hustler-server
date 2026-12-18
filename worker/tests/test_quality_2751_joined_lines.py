"""p6714 (#2751), 16 Dec replay: the product's captions still printed over the
film's own subtitles through most of the first minute. The upload is 12
episodes joined (1,250 s): the band was read once every 1.04 s and samples were
joined only within 1.0 s, so every reading became its own 0.7 s span with holes
between; a one-word line fell under the ink threshold; a leopard-print costume
blanked the mask; and in one window a top text block outranked the subtitle
line. Measured on the joined source: 752 of 1,969 spoken words were left
unmuted before, 0 after."""
import numpy as np
import cv2

import agent_tools
import inpaint


def _words(spans):
    out = []
    for a, b in spans:
        t = a
        while t + 0.3 <= b + 1e-9:
            out.append({"w": "palavra", "t0": t, "t1": t + 0.3})
            t += 0.35
        out[-1]["w"] = "fim."
    return out


def test_readings_a_period_apart_join_into_one_line():
    words = _words([(10.0, 16.0)])
    act = [(10.0 + 1.04 * i, True) for i in range(6)]
    spans = agent_tools._own_line_spans([(0.0, None, act)], words, 1.04)
    assert len(spans) == 1
    a, b = spans[0]
    assert a <= 10.0 and b >= 15.9


def test_an_unreadable_busy_sample_takes_its_neighbours_reading():
    words = _words([(1.0, 3.0), (5.0, 9.0)])
    act = [(5.25, True), (5.75, None), (6.25, None), (6.75, True),
           (7.25, False), (7.75, False), (8.25, False), (8.75, False),
           (1.25, False), (1.75, False), (2.25, False), (2.75, False)]
    act.sort()
    spans = agent_tools._own_line_spans([(0.0, None, act)], words, 0.5)
    on = lambda t: any(a <= t <= b for a, b in spans)  # noqa: E731
    assert on(6.0) and on(6.5)
    assert not on(8.0) and not on(2.0)


def test_a_subtitled_window_leaves_all_its_speech_to_the_film():
    # the film's line comes up a beat after the first word of each line
    words = _words([(0.0, 2.0), (3.0, 5.0), (6.0, 8.0), (9.0, 11.0)])
    act = []
    for a in (0.0, 3.0, 6.0, 9.0):
        act += [(a + 0.1, False), (a + 0.6, True), (a + 1.1, True),
                (a + 1.6, True)]
    spans = agent_tools._own_line_spans([(0.0, None, act)], words, 0.5)
    for w in words:
        mid = (w["t0"] + w["t1"]) / 2
        assert any(a <= mid <= b for a, b in spans), w


def test_a_partly_subtitled_film_keeps_its_unprinted_speech():
    words = [{"w": f"w{i}", "t0": 0.5 + i * 0.5, "t1": 0.9 + i * 0.5}
             for i in range(14)]
    act = [(0.25 + 0.5 * i, 1.0 <= 0.25 + 0.5 * i <= 3.0
            or 5.0 <= 0.25 + 0.5 * i <= 7.0) for i in range(16)]
    spans = agent_tools._own_line_spans([(0.0, None, act)], words, 0.5)
    on = lambda t: any(a <= t <= b for a, b in spans)  # noqa: E731
    assert on(2.0) and on(6.0) and not on(4.0)


def test_the_band_that_follows_the_speech_is_chosen():
    words = _words([(0.0, 3.0), (6.0, 9.0)])
    hud = [(t / 2.0, True) for t in range(24)]            # always on
    line = [(t / 2.0, (t / 2.0 < 3.0) or (6.0 <= t / 2.0 < 9.0))
            for t in range(24)]
    assert agent_tools._speech_agreement(line, words) > \
        agent_tools._speech_agreement(hud, words)


def test_a_one_word_line_centred_in_the_band_is_seen():
    band = np.zeros((170, 440), np.uint8)
    band[70:95, 195:245] = 255          # "Vera!": 50 px of a 440 px band
    assert band.mean() <= 12            # the old reading missed it
    assert inpaint._centred_line(band)
    edge = np.zeros((170, 440), np.uint8)
    edge[70:95, 10:60] = 255            # a stroke at the band's edge
    assert not inpaint._centred_line(edge)


def test_the_band_read_crops_odd_boxes_without_shearing(tmp_path):
    clip = str(tmp_path / "odd.mp4")
    frames = []
    for i in range(10):
        f = np.full((640, 360, 3), 90, np.uint8)
        if i >= 5:
            cv2.putText(f, "Eu nao consigo!", (60, 470), cv2.FONT_HERSHEY_SIMPLEX,
                        0.9, (255, 255, 255), 2, cv2.LINE_AA)
        frames.append(f)
    w = cv2.VideoWriter(clip, cv2.VideoWriter_fourcc(*"mp4v"), 2, (360, 640))
    for f in frames:
        w.write(f)
    w.release()
    act = inpaint.band_activity(clip, (41, 437, 317, 487), fps=2.0)
    assert len(act) >= 8
    assert not any(on for t, on in act if t < 2.4)
    assert all(on for t, on in act if t > 2.6)


def test_a_crop_that_leaves_the_film_s_line_out_keeps_our_captions():
    import captions
    cap = {"mode": "from_transcript", "own_print": [[0.0, 10.0]],
           "own_print_band": [0.35, 0.05, 0.65, 0.15], "own_print_src_ar": 16 / 9}
    edl = {"keep": [[0.0, 10.0]], "captions": cap,
           "frame": {"mode": "crop", "ratio": "9:16", "focus_x": 0.82}}
    assert captions.own_print_spans(edl) == []            # the 9:16 window sits on the webcam, right
    edl["frame"]["focus_x"] = 0.5
    assert captions.own_print_spans(edl)                   # the line is in the picture: muted there
    edl["frame"] = {"mode": "pad_blur", "ratio": "9:16"}
    assert captions.own_print_spans(edl)


def test_captions_the_film_s_own_line_mutes_everywhere_need_no_caption_pages():
    """18 Dec replay of p6714: every word sat under the film's own line, nothing was drawn, and
    'Captions have no rendered risk-state review pages' stayed open over 26 renders."""
    import quality_verifier as qv
    index = {"words": [{"w": "Eu", "t0": 1.0, "t1": 1.3}, {"w": "não", "t0": 1.35, "t1": 1.7},
                       {"w": "consigo!", "t0": 1.75, "t1": 2.3}],
             "video": {"duration": 10.0, "width": 576, "height": 1024}}
    edl = {"keep": [[0.0, 10.0]], "captions": {"mode": "from_transcript", "own_print": [[0.5, 3.0]]}}
    assert qv._no_caption_event(edl, index)
    assert qv._captions_all_muted(edl, {"duration_s": 10.0}, index)
    edl["captions"]["own_print"] = [[0.5, 1.2]]
    assert not qv._no_caption_event(edl, index)
