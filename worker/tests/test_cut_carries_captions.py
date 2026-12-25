"""p6933 (#3611): whatever removes footage removes the hand-timed captions that sat on it.

cut_range 10.8-11.68 s of a 65 s talking video left the manual caption "as" (10.82-11.16 s) in the edit; the
verifier filed invisible_manual_caption (not justifiable), refused the justification three times, and the reply
told the customer the film was not cleared for export. The words, captions and keep below are p6933's own
(index words around the cut and at the end, EDL v4's captions 9.6-13 s, v4's keep).

Run:  python -m pytest tests/test_cut_carries_captions.py -q     (from worker/)
"""

import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_tools                                            # noqa: E402
import db as dbx                                              # noqa: E402
import quality_verifier                                       # noqa: E402

DUR = 65.178
FX = {"words": [{"w": "of", "t0": 8.24, "t1": 8.56}, {"w": "people", "t0": 8.56, "t1": 9.28}, {"w": "using", "t0": 9.76, "t1": 10.24}, {"w": "grace", "t0": 10.24, "t1": 10.8}, {"w": "as", "t0": 10.8, "t1": 11.12}, {"w": "a", "t0": 11.12, "t1": 11.68}, {"w": "as", "t0": 11.68, "t1": 11.92}, {"w": "a", "t0": 11.92, "t1": 12.08}, {"w": "license", "t0": 12.08, "t1": 12.56}, {"w": "to", "t0": 12.56, "t1": 12.8}, {"w": "continually", "t0": 12.8, "t1": 13.44}, {"w": "sin", "t0": 13.44, "t1": 13.84}, {"w": "without", "t0": 13.84, "t1": 14.32}, {"w": "is", "t0": 63.092, "t1": 63.332}, {"w": "a", "t0": 63.332, "t1": 63.492}, {"w": "requirement", "t0": 63.492, "t1": 63.732}, {"w": "to", "t0": 63.732, "t1": 63.972}, {"w": "truly", "t0": 63.972, "t1": 64.452}, {"w": "be", "t0": 64.452, "t1": 64.612}, {"w": "a", "t0": 64.612, "t1": 64.772}, {"w": "Christian.", "t0": 64.772, "t1": 65.012}], "caps": [{"text": "using", "start": 9.82, "end": 10.29}, {"text": "using grace", "start": 10.29, "end": 10.82}, {"text": "as", "start": 10.82, "end": 11.16}, {"text": "as a", "start": 11.16, "end": 11.72}, {"text": "as a as", "start": 11.72, "end": 11.96}, {"text": "as a as a", "start": 11.96, "end": 12.19}, {"text": "license", "start": 12.19, "end": 12.62}, {"text": "to", "start": 12.62, "end": 12.82}, {"text": "continually", "start": 12.82, "end": 13.49}], "keep": [[8.56, 9.405], [9.635, 17.27], [18.14, 22.23], [22.3, 30.07], [31.615, 33.25], [53.115, 58.84], [59.447, 61.457], [62.007, 65.14]]}


class _FakeDb:
    def __init__(self, edl):
        self.rows = [{"version": 4, "json": edl}]

    def run(self, fn, *args):
        if fn is dbx.latest_edl:
            return copy.deepcopy(self.rows[-1])
        if fn is dbx.insert_edl:
            row = {"version": self.rows[-1]["version"] + 1, "json": copy.deepcopy(args[1])}
            self.rows.append(row)
            return row["version"]
        if fn is dbx.get_edl_version:
            return next((copy.deepcopy(r) for r in self.rows if r["version"] == args[1]), None)
        return None


def _ctx(edl=None):
    edl = edl or {"keep": [list(k) for k in FX["keep"]], "captions": copy.deepcopy(FX["caps"])}
    fake = _FakeDb(edl)
    ctx = agent_tools.ToolContext(
        fake, {"id": 146963}, {"id": 6933, "chat_session_id": 2},
        {"video": {"duration": DUR, "width": 1080, "height": 1920, "fps": 30, "has_audio": True},
         "words": FX["words"], "sentences": [], "silences": [], "shots": []}, "/tmp")
    return ctx, fake


def _caps(fake):
    return fake.rows[-1]["json"]["captions"]


def _findings(fake):
    return [f for f in quality_verifier._caption_findings(fake.rows[-1]["json"])
            if f.get("code", f.get("kind")) == "invisible_manual_caption" or "invisible_manual_caption" in str(f)]


def test_p6933_cut_takes_its_caption_and_leaves_no_finding():
    ctx, fake = _ctx()
    res = agent_tools.cut_range(ctx, 10.8, 11.68, snap_to_words=False)
    assert res.startswith("EDL v4 -> v5"), res
    texts = [(c["text"], c["start"], c["end"]) for c in _caps(fake)]
    assert ("as", 10.82, 11.16) not in texts
    assert not _findings(fake)
    assert "CAPTIONS FOLLOW THE CUT" in res and '"as"' in res
    # the caption partly on the cut keeps what is seen: "using grace" stays whole, its end is on kept footage
    assert any(t == "using grace" for t, _, _ in texts)


def test_restoring_the_range_brings_its_caption_back():
    ctx, fake = _ctx()
    agent_tools.cut_range(ctx, 10.8, 11.68, snap_to_words=False)
    res = agent_tools.restore_range(ctx, 10.8, 11.68, snap_to_words=False)
    assert res.startswith("EDL v5 -> v6"), res
    assert ("as", 10.82, 11.16) in [(c["text"], c["start"], c["end"]) for c in _caps(fake)]
    assert "are back" in res


def test_a_leftover_saved_earlier_is_tidied_on_the_next_write():
    keep = [[8.56, 9.405], [9.635, 10.8], [11.68, 17.27], [62.007, 65.14]]
    ctx, fake = _ctx({"keep": keep, "captions": copy.deepcopy(FX["caps"])})   # v5 as it was saved
    assert quality_verifier._caption_findings(fake.rows[-1]["json"])
    res = agent_tools.set_frame(ctx, "9:16", "crop")
    assert res.startswith("EDL v"), res
    assert not quality_verifier._caption_findings(fake.rows[-1]["json"])


def test_a_cut_after_the_last_word_says_nothing_was_said_there():
    ctx, fake = _ctx()
    res = agent_tools.cut_range(ctx, 65.02, 65.14, snap_to_words=False)
    assert "NO SPEECH REMOVED" in res and "nothing was said after that line" in res, res
    assert '"Christian."' in res
