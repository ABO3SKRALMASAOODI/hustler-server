"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


def test_kinetic_text_on_a_one_image_programme():
    # p6445 (#2072): refused "no main video to put kinetic text on".
    from tests.test_round82e_grammar import _KCtx
    ctx = _KCtx([], keep=[])
    ctx.has_main_video = False
    ctx._edl["json"]["inserts"] = [{"id": "ins1", "asset_key": "a/b.png",
                                    "kind": "image", "at_output_s": 0.0,
                                    "duration_s": 8.0}]
    r = agent_tools.add_kinetic_text(ctx, phrases=[
        {"text": "WAIT FOR IT", "start": 0.5, "end": 2.0},
        {"text": "NO WAY", "start": 3.0, "end": 4.5}])
    assert r.startswith("EDL v"), r
    assert [t["text"] for t in ctx.written["texts"]] == ["WAIT FOR IT", "NO WAY"]
