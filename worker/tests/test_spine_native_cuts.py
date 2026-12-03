"""The base keep ends on the upload's own cut, not a frame past it (p6092 21.17 s, round 6)."""
from score.picture_cuts import align_source_spans


def test_a_picture_stretch_of_the_spine_ends_on_the_measured_cut_and_a_voice_stretch_keeps_its_word_edges():
    record = {"fps": 15.0, "native_cuts": [[102.9333, 102.931], [40.0, 40.02]]}
    l1 = {"items": [], "spine": [{"f": [0, 15], "src": [102.45, 102.95]}, {"f": [15, 30], "src": [39.5, 40.03]}]}
    align_source_spans(l1, record, talk=[False, True])
    assert l1["spine"][0]["src"] == [102.431, 102.931]          # the stretch keeps its length and ends on the cut
    assert l1["spine"][1]["src"] == [39.5, 40.03]


def test_without_talk_flags_every_stretch_is_aligned():
    l1 = {"items": [{"pic": "main", "src": [10.0, 10.49]}], "spine": [{"f": [0, 15], "src": [9.0, 10.49]}]}
    align_source_spans(l1, {"fps": 15.0, "native_cuts": [[10.5, 10.5]]})
    assert l1["items"][0]["src"][1] == 10.5 and l1["spine"][0]["src"] == [9.01, 10.5]
