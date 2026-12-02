"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


def _toks(spec, t=0.0, step=0.12):
    out = []
    for tok in spec:
        out.append({"w": tok, "t0": round(t, 3), "t1": round(t + step, 3)})
        t += step
    return out


def test_thai_tokens_become_words_never_split_inside_a_cluster():
    # p6484 (#1897): per-syllable Thai tokens, a vowel sign on its own.
    import captions
    import word_segment
    toks = _toks(["สวัส", "ดี", "ครับ", "วัน", "นี้", "เรา", "จะ", "พูด",
                  "เรื่อง", "ความ", "ละ", "เอียด"])
    out = captions.rejoin_split_words(toks)
    words = [w["w"] for w in out]
    assert "".join(words) == "".join(t["w"] for t in toks)
    if word_segment._runtime():
        assert "สวัสดี" in words and "ละเอียด" in words
    # no word starts with a combining mark (a detached vowel/tone sign)
    import unicodedata
    assert all(not unicodedata.category(w[0]).startswith("M") for w in words)
    assert all(a["t1"] <= b["t0"] + 1e-6 for a, b in zip(out, out[1:]))


def test_detached_mark_rejoins_without_a_runtime(monkeypatch):
    import word_segment
    monkeypatch.setattr(word_segment, "_icu_bounds", lambda lang, text: None)
    toks = _toks(["ก", "ี", "ด"])          # ี is a combining vowel sign
    out = word_segment.regroup(toks)
    assert [w["w"] for w in out][0].startswith("กี")


def test_english_captions_untouched():
    import captions
    toks = _toks(["hello", "world"])
    assert captions.rejoin_split_words(toks) is toks
