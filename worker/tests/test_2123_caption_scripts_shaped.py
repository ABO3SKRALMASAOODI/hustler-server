"""#2123 / p6880 (20 Dec 2026): the chain's running captions drew Urdu with broken joining
(heh-goal and yeh-barree detached at 9.8 s and 14.0 s, render 48471). The caption face has no
Arabic, so libass fell back glyph by glyph into two faces and HarfBuzz could not join across them.
Each run of a complex script is now set in ONE face that covers it."""
import captions as C

URDU = "یہ بہت اچھا کھیل ہے"


def _dialogues(tmp_path, text, style=None):
    path = tmp_path / "c.ass"
    C.write_ass([{"start": 0.0, "end": 2.0, "text": text}], str(path), style or {"font": "Montserrat"})
    return [l for l in path.read_text(encoding="utf-8").splitlines() if l.startswith("Dialogue:")]


def test_an_urdu_line_is_one_run_in_one_face(tmp_path):
    (line,) = _dialogues(tmp_path, URDU)
    assert line.endswith("{\\fnNoto Sans Arabic}" + URDU + "{\\fn}")


def test_only_the_script_run_changes_face_and_tags_stay_whole(tmp_path):
    text = "{\\k20}GOAL {\\c&H00FFFF&}یہ ہے! ok"
    out = C.shape_complex_scripts(text)
    assert out == "{\\k20}GOAL {\\c&H00FFFF&}{\\fnNoto Sans Arabic}یہ ہے{\\fn}! ok"
    assert C.shape_complex_scripts("Robotę PÓŁTORA café") == "Robotę PÓŁTORA café"
    # a face the event set itself is the one the run returns to
    assert C.shape_complex_scripts("{\\fnAnton}A یہ B") == "{\\fnAnton}A {\\fnNoto Sans Arabic}یہ{\\fnAnton} B"
    # a line break ends the run; Tamil gets its own face
    assert C.shape_complex_scripts("یہ\\Nہے") == "{\\fnNoto Sans Arabic}یہ{\\fn}\\N{\\fnNoto Sans Arabic}ہے{\\fn}"
    assert C.shape_complex_scripts("வணக்கம் நண்பா").startswith("{\\fnNoto Sans Tamil}வணக்கம் நண்பா")
