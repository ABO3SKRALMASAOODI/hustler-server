"""spoken_numbers: a numeral in a spoken line written out as it is said (9 Dec 2026, long-form run 12092205-1ec3d7)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spoken_numbers as S  # noqa: E402


def test_numbers_are_written_as_said():
    cases = {
        "Cytochrome P450 enzymes": "Cytochrome P four fifty enzymes",
        "teams of Gemini 4 agents": "teams of Gemini four agents",
        "a 2.5x gain": "a two point five times gain",
        "from 481 to 333 qubits": "from four hundred eighty-one to three hundred thirty-three qubits",
        "In 1973, they raised $5 billion.": "In nineteen seventy-three, they raised five billion dollars.",
        "$3M and 50% of 1,000 people": "three million dollars and fifty percent of one thousand people",
        "November 23rd, 2026": "November twenty-third, twenty twenty-six",
        "in 2005": "in two thousand five",
        "the 1990s and the 80s": "the nineteen nineties and the eighties",
        "GPT-5 on H100s, 24/7": "GPT five on H one hundreds, twenty-four seven",
        "from 2020-2025": "from twenty twenty to twenty twenty-five",
        "no figure here.": "no figure here.",
    }
    for text, want in cases.items():
        assert S.say_numbers(text) == want, text
        assert not any(c.isdigit() for c in S.say_numbers(text))


def test_display_items_stay_on_their_spoken_word():
    seg = dict(say="It cost $5 billion in 2026, Gemini 4 said.", show=[dict(text="GEMINI 4", word_i=6)],
               emphasis=["$5 billion"])
    notes = S.speak_segment(seg)
    assert seg["say"] == "It cost five billion dollars in twenty twenty-six, Gemini four said."
    assert seg["say"].split()[seg["show"][0]["word_i"]] == "Gemini"
    assert seg["show"][0]["text"] == "GEMINI 4"          # on-screen text keeps its digits
    assert seg["emphasis"] == ["five billion dollars"] and len(notes) == 1
