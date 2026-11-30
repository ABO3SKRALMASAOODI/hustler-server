import numpy as np
import inpaint


def test_sparse_votes_follow_first_caption_and_longer_lines(monkeypatch):
    core = np.zeros((240, 420), dtype=np.uint8)
    core[204:216, 160:260] = 255
    wide = core.copy()
    wide[204:216, 70:350] = 255
    def frame(path, at, w, h):
        return wide if 4 < at < 13 else np.zeros_like(core)
    monkeypatch.setattr(inpaint, "_grab", frame)
    monkeypatch.setattr(inpaint, "_line_mask", lambda f: f)
    box, start, end = inpaint._subtitle_span("copy", (150, 198, 270, 230),
                                             [(10., core)], 0., 20., 10., 420, 240)
    assert 4 < start <= 5 and 12 <= end < 13
    assert box == (66, 198, 354, 230)
