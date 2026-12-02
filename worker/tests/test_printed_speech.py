"""An upload that prints its narration anywhere in the frame is not captioned twice (p6329, round 6)."""
import source_typography as T


def _index(printed):
    words = [{"w": w, "t0": 0.5 + i * 0.3} for i, w in enumerate("Some projects can't wait until morning when it mattered we deployed our engineering team overnight on site".split())]
    lines = ["Some projects can't wait until morning.", "When it mattered, we deployed our engineering team overnight on site."] if printed else ["KTC", ""]
    ev = [{"evidence_id": f"e{i}", "representative_t": t, "visible_text": lines[i % 2]} for i, t in enumerate((0.5, 2.0, 3.5))]
    return {"words": words, "visual_storyboard": {"evidence": ev}}


def test_narration_printed_on_the_cards_is_measured_from_the_frames_and_the_words():
    assert T.printed_speech_share(_index(True)) > 0.9
    assert T.printed_speech_share(_index(False)) < 0.2


def test_too_few_words_is_no_measure():
    assert T.printed_speech_share({"words": [{"w": "hi", "t0": 0}], "visual_storyboard": {"evidence": []}}) is None
