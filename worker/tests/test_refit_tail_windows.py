import edit_batch
import schemas


def test_clip_source_refit_clips_title_and_grain_together():
    edl = schemas.default_edl(3.7)
    ops = [{"action": "upsert", "layer": "inserts", "id": "i",
            "value": {"asset_key": "clip", "kind": "video", "at_output_s": 3.7, "duration_s": 6.2}},
           {"action": "upsert", "layer": "texts", "id": "t", "value": {"text": "Final", "start": 7, "end": 9.9}},
           {"action": "set", "layer": "effects", "value": {"stylize": [{"id": "g", "kind": "grain", "intensity": .3, "start": 0, "end": 9.9}]}}]
    notes = []
    result = edit_batch.apply_batch(edl, ops, 3.7, {"clip": {"duration_s": 6.12}}, notes)
    assert result["texts"][0]["end"] == result["effects"]["stylize"][0]["end"] == 9.8
    assert any("9.8s" in n for n in notes)
