"""#2399 (p6556): two Devanagari title lines drawn on top of each other: the
faces lacked the script and the lines were spaced for Latin capitals."""
import type_space


def _p6556():
    return [{"id": "tx.b01.big.0", "text": "कक्षा आकलन", "font": "Inter Display Black",
             "font_size": 0.1538, "x": 0.5, "y": 0.227, "start": 0.0, "end": 1.0},
            {"id": "tx.b01.big.1", "text": "दो अहम सवाल", "font": "Plus Jakarta Sans ExtraBold",
             "font_size": 0.09, "x": 0.5, "y": 0.288, "start": 0.0, "end": 1.0}]


def test_a_face_that_lacks_the_script_is_swapped_for_one_that_has_it():
    name, path = type_space.face_for("Inter Display Black", "कक्षा आकलन")
    assert name == "Poppins Black" and type_space.covers(path, "कक्षा आकलन")
    assert type_space.face_for("Inter Display Black", "CLASS")[0] == "Inter Display Black"


def test_stacked_lines_are_spaced_from_their_shaped_height():
    out, moved = type_space.space_stacks(_p6556(), 1080, 1920)
    a, b = out
    ha = type_space.ink_height(type_space.face_for(a["font"], a["text"])[1], a["text"], 0.1538 * 1080)
    hb = type_space.ink_height(type_space.face_for(b["font"], b["text"])[1], b["text"], 0.09 * 1080)
    assert (b["y"] - a["y"]) * 1920 >= (ha + hb) / 2 and moved >= 1


def test_lines_already_apart_or_at_other_times_stay():
    texts = _p6556()
    texts[1]["start"], texts[1]["end"] = 2.0, 3.0
    out, _m = type_space.space_stacks(texts, 1080, 1920)
    assert [t["y"] for t in out] == [0.227, 0.288]
