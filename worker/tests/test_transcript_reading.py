"""The recognizer's doubted words are read in their sentence (p6338, round 6).

Whisper heard "ละเอียด" (detail) as "ละ" "ละ" "เย็ด", and the joined caption printed an obscenity.
"""
import json

import transcript_reading as R
from schemas import Word

# p6338's index, source 6.68-8.06 s
P6338 = [("เห็น", 6.68, 6.94, .67), ("ละ", 6.94, 7.1, .55), ("ละ", 7.1, 7.2, .32), ("เย็ด", 7.2, 7.38, .48),
         ("แทบ", 7.38, 7.86, .43), ("พวก", 7.86, 8.06, .81), ("จุด", 8.06, 8.3, .9), ("เลย", 8.3, 8.5, .95)]


def _words():
    return [Word(w=w, t0=a, t1=b, confidence=c) for w, a, b, c in P6338]


def _sentences(n):
    return [{"wi0": 0, "wi1": n - 1}]


def test_a_misheard_run_becomes_what_was_said_over_its_own_seconds(monkeypatch):
    words = _words()
    asked = []

    def ask_text(system, user, **kw):
        asked.append((user, kw["purpose"]))
        return {"text": json.dumps([{"a": 1, "z": 3, "said": "ละเอียด"}, {"a": 4, "z": 5, "said": "แทบทุก"}])}

    import llm
    monkeypatch.setattr(llm, "ask_text", ask_text)
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    out = R.read(words, _sentences(len(words)), "th", warnings := [])
    assert [w.w for w in out] == ["เห็น", "ละเอียด", "แทบทุก", "จุด", "เลย"]
    assert (out[1].t0, out[1].t1, out[1].confidence) == (6.94, 7.38, None)
    assert out[0] == words[0] and out[-1] == words[-1]
    assert "1:ละ?" in asked[0][0] and "0:เห็น " in asked[0][0] and asked[0][1] == "transcript_reading"
    assert warnings


def test_a_run_the_recognizer_was_sure_of_or_across_sentences_is_not_rewritten():
    words = _words()
    lines = [(0, 4), (5, 7)]
    fixes = [{"a": 6, "z": 7, "said": "x"},          # no doubted word in it
             {"a": 4, "z": 5, "said": "y"},          # crosses two sentences
             {"a": 0, "z": 0, "said": "เห็น"},        # unchanged
             {"a": "q", "z": 1, "said": "z"}, {}]
    out, changes = R.apply(words, lines, fixes)
    assert out == words and changes == []


def test_no_answer_keeps_the_recognizers_words(monkeypatch):
    import llm
    monkeypatch.setattr(llm, "ask_text", lambda *a, **k: None)
    words = _words()
    assert R.read(words, _sentences(len(words)), "th") is words
    sure = [Word(w="hello", t0=0, t1=.4, confidence=.99)]
    assert R.read(sure, _sentences(1), "en") is sure
