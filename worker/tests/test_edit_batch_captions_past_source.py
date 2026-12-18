"""apply_edit_batch places captions written past the footage (P0 #77, 18 Dec 2026).

A trial customer's 45 s narration over a 30.85 s upload: one batch lengthened
the film with a tail clip and set the narration's captions to the new end. The
batch was refused whole ("captions[7]: end 31.5 exceeds the limit 30.85s"), the
film grew in a second batch without them and the request ended partial. The
lines past the footage now become subtitles on the film's timeline, and a line
written on the output clock over kept footage maps onto that footage.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import edit_batch  # noqa: E402
from schemas import default_edl, program_duration  # noqa: E402

CLIP = "clips/1/tail.mp4"
KEYS = {CLIP: {"duration_s": 20.0}}


def _ops(captions):
    return [
        {"action": "upsert", "layer": "inserts",
         "value": {"id": "tail", "kind": "video", "asset_key": CLIP,
                   "duration_s": 14.0, "at_output_s": 30.85, "mute": True}},
        {"action": "set", "layer": "captions", "value": captions}]


def test_captions_past_the_footage_become_subtitles_not_a_refusal():
    notes = []
    caps = [{"start": 0.0, "end": 4.0, "text": "first line"},
            {"start": 26.0, "end": 31.5, "text": "crosses the end"},
            {"start": 36.0, "end": 41.9, "text": "DM us on Instagram"}]
    out = edit_batch.apply_batch(default_edl(30.85), _ops(caps), 30.85, KEYS,
                                 notes=notes)
    assert program_duration(out) > 44
    assert [c["text"] for c in out["captions"]] == ["first line"]
    subs = [t for t in out["texts"] if t["id"].startswith("tx.cap")]
    assert [(t["text"], t["start"], t["end"], t["template"]) for t in subs] == [
        ("crosses the end", 26.0, 31.5, "subtitle"),
        ("DM us on Instagram", 36.0, 41.9, "subtitle")]
    assert any("set as subtitles" in n for n in notes), notes


def test_output_clock_line_over_kept_footage_maps_to_source():
    # keep 0-10 and 20-30.85: a 20.85 s programme; output 10 s = source 20 s
    edl = default_edl(30.85)
    edl["keep"] = [[0.0, 10.0], [20.0, 30.85]]
    notes = []
    caps = [{"start": 2.0, "end": 4.0, "text": "on source"},
            {"start": 12.0, "end": 15.0, "text": "cut on source, kept as is"},
            {"start": 18.0, "end": 31.0, "text": "past the source"}]
    out = edit_batch.apply_batch(edl, [
        {"action": "set", "layer": "captions", "value": caps}], 30.85, {},
        notes=notes)
    by_text = {c["text"]: (c["start"], c["end"]) for c in out["captions"]}
    assert by_text == {"on source": (2.0, 4.0),
                       "cut on source, kept as is": (12.0, 15.0),
                       "past the source": (28.0, 30.85)}
    assert any("output clock" in n for n in notes), notes


def test_captions_inside_the_footage_are_untouched():
    caps = [{"start": 1.0, "end": 3.0, "text": "a"},
            {"start": 28.0, "end": 30.8, "text": "b"}]
    out = edit_batch.apply_batch(default_edl(30.85), [
        {"action": "set", "layer": "captions", "value": caps}], 30.85, {})
    assert [(c["start"], c["end"]) for c in out["captions"]] == [
        (1.0, 3.0), (28.0, 30.8)]
    assert not [t for t in out.get("texts") or [] if t["id"].startswith("tx.cap")]
