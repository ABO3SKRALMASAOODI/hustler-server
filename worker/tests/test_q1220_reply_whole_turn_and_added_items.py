"""p6879 (19 Dec 2026). Turn 2 read "remove the filter and all the text u put" as also the game's own
lettering (13 min erasing it); the provenance named the first cut's titles but not its grade and said
nothing about the picture's own lettering. Turn 1's reply after a repair pass was only that pass's
side note ("I also restored 0.2s ..."), hiding that the song was removed."""
import edit_provenance as ep
from score import asks


def _rows():
    up = {"keep": [[0.0, 130.0]]}
    fc = {"keep": [[10.0, 30.0]], "effects": {"grade": "vibrant"},
          "texts": [{"id": "t1", "text": "DON'T LOOK", "start": 0.0}, {"id": "t2", "text": "RUN", "start": 6.0}]}
    return [{"version": 1, "created_by": "agent", "json": up}, {"version": 2, "created_by": "agent", "json": fc}]


def test_the_grade_is_listed_as_an_addition_and_the_pictures_lettering_as_the_uploads():
    text = ep.describe(_rows(), source_s=130.0, first_cut_versions={2})
    placed = [l for l in text.splitlines() if l.startswith("- In the film now, placed by the automatic first cut")]
    assert placed and "colour grade grade 'vibrant'" in placed[0] and "title t1 'DON'T LOOK'" in placed[0]
    assert "burned into the footage) is the upload's own" in text


def test_the_reply_after_a_check_is_written_for_the_whole_request():
    ledger = {"asks": [{"id": "a1", "want": "keep the video's own song as the beat", "kind": "change"}]}
    verdict = {"asks": [{"id": "a1", "state": "missing", "seen": "a library song still plays"}]}
    note = asks.repair_note(ledger, verdict)
    assert asks.WHOLE_REPLY in note
    unmoved = asks.unmoved_note(ledger, verdict)
    assert unmoved is None or asks.WHOLE_REPLY in unmoved
