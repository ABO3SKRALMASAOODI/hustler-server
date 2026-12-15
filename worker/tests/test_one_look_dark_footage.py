"""p6840 #3162 and p6834 #56: one look reaches every piece of the upload, and stacked contrast keeps a dark
scene's shadows (15 Dec 2026)."""
import renderer
import gradewin


def test_the_uploads_own_pieces_take_the_takes_tone():
    piece = {"asset_key": "originals/6840/ab12.mp4", "fit": "cover", "kind": "video"}
    assert renderer.takes_tone(piece)
    assert renderer.takes_tone(dict(piece, asset_key="main"))
    assert not renderer.takes_tone(dict(piece, asset_key="fetched/6840/stock.mp4"))
    assert not renderer.takes_tone(dict(piece, fit=None))


def test_preset_and_custom_contrast_are_one_curve():
    chain = renderer.grade_custom_chain({"contrast": 1.15})          # alone: its own eq, as the strip shows
    assert "contrast=1.15" in chain
    import gradelut
    real = gradelut.fast_chain
    gradelut.fast_chain = lambda c: c
    try:
        g = renderer.global_grade_chain("cinematic", {"contrast": 1.15})
    finally:
        gradelut.fast_chain = real
    assert "contrast=" not in g and g.count("curves=master") == 1


def test_stacked_contrast_keeps_the_dark():
    x = 24.5 / 255
    old = 0.5 + (0.5 + (x - 0.5) * 1.12 - 0.5) * 1.15                 # the two eq passes p6834 met
    new = renderer.protected_contrast_y(x, 1.12 * 1.15)
    assert old <= 0.0 < new and new >= 0.8 * x - 1e-9
    assert renderer.protected_contrast_y(0.8, 1.2) > 0.8              # highlights still open up
    v = int(16 + 219 * x)
    assert gradewin.y_table(None, 1.06)[v] >= int(16 + 219 * x * 0.8) - 1
