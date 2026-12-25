"""#2606 (p6636): an inserted film carried the program; cut_range 0-10.83,
apply_edit_batch keep=[], keep_segments [0,0.04] and cut_output_range were
all REJECTED "would remove all kept footage", so the 11 s upload stayed at
116.4-127.2 s of the delivery. Dropping the upload now makes the edit a
clip-only canvas program of the inserts."""
import agent_tools
import schemas
from tests.w0c_support import tool_context


def _edl():
    edl = schemas.default_edl(10.83)
    edl["keep"] = [[0.0, 10.83]]
    edl["inserts"] = [{"id": "ins1", "kind": "video",
                       "asset_key": "media/7/film.mp4", "at_output_s": 0.0,
                       "duration_s": 116.4, "source_start_s": 0.0}]
    return edl


def _check(fake, out):
    assert out.startswith("EDL v"), out
    assert "REJECTED" not in out
    saved = fake.rows[-1]["json"]
    assert saved["keep"] == [] and saved["canvas"]["width"] == 1920
    assert schemas.program_duration(saved) == 116.4


def test_cut_range_of_the_whole_upload_leaves_the_inserted_film():
    ctx, fake = tool_context(_edl(), duration=10.83)
    _check(fake, agent_tools.cut_range(ctx, 0, 10.83))


def test_keep_segments_and_cut_output_range_do_the_same():
    ctx, fake = tool_context(_edl(), duration=10.83)
    _check(fake, agent_tools.keep_segments(ctx, [[0.0, 0.04]],
                                           snap_to_words=False))
    ctx, fake = tool_context(_edl(), duration=10.83)
    _check(fake, agent_tools.cut_output_range(ctx, 116.4, 127.23))


def test_a_batch_keep_of_nothing_is_the_inserted_film():
    ctx, fake = tool_context(_edl(), duration=10.83)
    out = agent_tools.apply_edit_batch(ctx, fake.rows[-1]["version"],
        [{"action": "set", "layer": "keep", "value": []}], "drop_upload")
    _check(fake, out)


def test_with_no_insert_there_is_nothing_to_play():
    edl = _edl()
    edl["inserts"] = []
    ctx, fake = tool_context(edl, duration=10.83)
    res = agent_tools.cut_range(ctx, 0, 10.83)
    assert res.startswith("NOT POSSIBLE AS A CUT") and "Delete project" in res   # #2179
