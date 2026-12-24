"""#2455 (p6587, p6589): the measured change told the customer "this turn changed the zooms" on a
grade-only edit. The first cut was saved with `effects: null` and the grade wrote `effects.zooms: []`;
the change list compared null with [] and called it a zoom change. Absent, null and empty are one now.

#1881 (p6375, p6582, p6587): the ask check's model ended a `line` with its own next key re-serialised
in the text ("...from the numbers.','line':'x"), and the line went under the reply verbatim. Every
string of a structured answer has that tail cut where it starts."""
import reply_grounding as rg
from score import asks

V1 = {"keep": [[0, 121.4]], "effects": None, "fx": [], "music": [], "motion": [], "frame": None}
V2 = {"keep": [[0, 121.4]], "fx": [], "music": [], "motion": [], "frame": None,
      "effects": {"key": None, "grade": "vibrant", "zooms": [], "custom": None, "stylize": None,
                  "transition": None, "grade_custom": None}}


def test_grade_only_edit_is_not_a_zoom_change():
    assert rg.edl_changes(V1, V2) == [{"layer": "grade", "text": "set the colour grade to vibrant"}]


def test_real_zoom_changes_still_read():
    z = {"id": "z1", "start": 1.0, "end": 2.0, "scale": 1.2}
    v3 = {**V2, "effects": {**V2["effects"], "zooms": [z]}}
    assert {"layer": "zoom", "text": "added 1 zoom"} in rg.edl_changes(V2, v3)
    v4 = {**V2, "effects": {**V2["effects"], "zooms": [{**z, "scale": 1.4}]}}
    assert {"layer": "zoom", "text": "changed the zooms"} in rg.edl_changes(v3, v4)
    # a stabilize pass is not a zoom (p6589's v3 -> v16)
    v5 = {**V2, "effects": {**V2["effects"], "stylize": [{"id": "st1", "kind": "stabilize"}]}}
    assert not [c for c in rg.edl_changes(V1, v5) if c["layer"] == "zoom"]


SCHEMA_KEYS = {"asks", "id", "seen", "state", "line", "full_length", "fulfilled_by", "unasked"}


def test_serialisation_tails_are_cut_from_every_string():
    cases = {
        # p6587 job 142463
        "The whole film has a vibrant grade applied, but I can only confirm the look from the frames, "
        "not the exact 0% slider settings from the numbers.','line':'x":
            "The whole film has a vibrant grade applied, but I can only confirm the look from the frames, "
            "not the exact 0% slider settings from the numbers.",
        # p6582 job 142437
        "I cannot confirm from the film that the doctor's voice is audibly cleaner and clearer.','":
            "I cannot confirm from the film that the doctor's voice is audibly cleaner and clearer.",
        "the cleanup across the full speech.','full_length':false}]": "the cleanup across the full speech.",
        # p6582 job 142431
        "how much the background noise dropped.  ','\n\n": "how much the background noise dropped.",
    }
    for raw, want in cases.items():
        value, cut = asks.repair_strings({"asks": [{"id": "a1", "line": raw}]}, SCHEMA_KEYS)
        assert value["asks"][0]["line"] == want and cut == 1


def test_ordinary_quotes_stay():
    for text in ("She said 'yes', 'no' and 'maybe'.", "Options: 'warm', 'cool'", "Done."):
        value, cut = asks.repair_strings({"line": text}, SCHEMA_KEYS)
        assert value["line"] == text and cut == 0


def test_reply_block_carries_no_tail(monkeypatch):
    raw = "I can only confirm the look from the frames.','line':'x"
    value, _ = asks.repair_strings({"asks": [{"id": "a1", "state": "partly", "line": raw}]},
                                   asks.schema_keys({"properties": {"asks": {"items": {
                                       "properties": {"line": {}, "state": {}}}}}}))
    block = asks.reply_block({"asks": [{"id": "a1"}]}, value)
    assert block == "\n\n- I can only confirm the look from the frames."
