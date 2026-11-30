import json
from edl_read import read_edl


def test_insert_section_labels_anchor_and_viewer_clocks():
    row = {"version": 26, "json": {"keep": [[0, 3.7]], "inserts": [
        {"id": "ins1", "at_output_s": 3.7}, {"id": "ins2", "at_output_s": 3.7}]}}
    view = "ins1 3.7-6.9s; ins2 6.9-10.1s"
    result = json.loads(read_edl(row, 4.4, view, sections=["inserts"]))
    assert result["viewer_order"] == view
    assert "sequentially" in result["insert_clock"]
