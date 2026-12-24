"""The first film keeps the ending its planner chose (p6917, #3563).

The planner of a 3-hour funeral film ended the story on s13 "touched." at
14.1 s. _fit_span ran on to 20 s and ended on the stray fragment "I what"
(s14), and its walk-back missed "touched." because that row alone has one
word, although it closes the sentence s11-s13 began. The rows below are
p6917's stored index sentences (indexes 4256), the first 17.
"""
import first_cut

ROWS = [
    {"id": "s1", "t0": 2.96, "t1": 6.24, "text": "Welcome, and thank you for being here to celebrate the life of"},
    {"id": "s2", "t0": 6.24, "t1": 9.04, "text": "our beloved mother, Ngogo Machaya."},
    {"id": "s3", "t0": 9.36, "t1": 12.64, "text": "We invite you to leave a message for Ngogo Tendai Machaya."},
    {"id": "s4", "t0": 13.085, "t1": 17.325, "text": "You might like to share a favorite memory, a story, something she"},
    {"id": "s5", "t0": 17.325, "t1": 21.005, "text": "taught you, a prayer, or simply a few words you wish you"},
    {"id": "s6", "t0": 21.005, "t1": 22.765, "text": "could say to her one more time."},
    {"id": "s7", "t0": 23.325, "t1": 24.525, "text": "Speak from your heart."},
    {"id": "s8", "t0": 24.525, "t1": 26.285, "text": "There's no right or wrong thing to say."},
    {"id": "s9", "t0": 26.89, "t1": 31.61, "text": "Whether your message is filled with laughter, tears, love, or gratitude, we"},
    {"id": "s10", "t0": 31.61, "t1": 32.81, "text": "would love to hear it."},
    {"id": "s11", "t0": 32.97, "t1": 36.97, "text": "These messages will become a precious keepsake for my family, allowing us"},
    {"id": "s12", "t0": 36.97, "t1": 40.65, "text": "to hear the voices, memories, and love of everyone whose life she"},
    {"id": "s13", "t0": 40.65, "t1": 40.97, "text": "touched."},
    {"id": "s14", "t0": 40.97, "t1": 41.85, "text": "I what"},
    {"id": "s15", "t0": 357.875, "t1": 358.275, "text": "Alright."},
    {"id": "s16", "t0": 358.275, "t1": 358.515, "text": "Yeah."},
    {"id": "s17", "t0": 358.515, "t1": 359.155, "text": "I'll see you."},
]


def _row(i):
    return next(r for r in ROWS if r["id"] == i)


def test_p6917_ends_on_the_planners_ending():
    start, end = first_cut._fit_span(ROWS, _row("s9"), _row("s13"), complete=True)
    assert start == 26.89
    assert end == 40.97            # "touched.", not "I what" (41.85)


def test_a_one_word_row_closing_a_long_sentence_ends_a_thought():
    m = [r["id"] for r in ROWS].index("s13")
    assert first_cut._ends_sentence(ROWS, m)
    assert not first_cut._ends_sentence(ROWS, m + 1)      # "I what"


def test_a_planner_ending_on_a_fragment_still_runs_to_a_whole_thought():
    # s12 ends mid-sentence: the span runs on to the sentence's end
    start, end = first_cut._fit_span(ROWS, _row("s9"), _row("s12"), complete=True)
    assert end == 40.97


def test_without_the_complete_rule_the_short_pick_still_runs_on():
    start, end = first_cut._fit_span(ROWS, _row("s9"), _row("s13"))
    assert end == 41.85
