"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


def test_depth_values_outside_the_schema_apply_at_the_nearest_value():
    # p6449 (#2152): ease 'ease_in_out', blur 6 and a dof with a still were
    # each refused by EDL validation.
    from tools_ext import depth_tools as dt
    from fx_schemas.depth import DepthFx
    item = {"id": "dp1", "type": "depth", "stage": "screen", "start": 3.6,
            "end": 4.6, "kind": "parallax", "source": None,
            "move": {"path": "push_in", "amount": 0.2, "ease": "ease_in_out"},
            "focus": None, "blur": None, "strength": None}
    notes = dt._fit_depth_item(item)
    assert item["move"]["ease"] == "in_out" and notes
    DepthFx.model_validate({k: v for k, v in item.items() if v is not None})
    dof = {"id": "dp2", "type": "depth", "stage": "world", "start": 3.6,
           "end": 4.6, "kind": "dof", "focus": {"on": "subject"}, "blur": 6,
           "source": {"kind": "asset", "asset_key": "generated/1/f.png"}}
    notes = dt._fit_depth_item(dof)
    assert dof["blur"] == 1.0 and dof["source"] is None and len(notes) == 2
    DepthFx.model_validate({k: v for k, v in dof.items() if v is not None})


def test_freeze_still_named_by_its_file_name_resolves(monkeypatch):
    from types import SimpleNamespace as NS
    from tools_ext import depth_tools as dt
    rows = [{"id": 7, "storage_key": "generated/6449/freeze-0f2f05c43b5d.png",
             "meta": {"filename": "freeze-4.10s.png"}}]
    ctx = NS(project_id=6449, db=NS(run=lambda fn, *a: rows))
    hit = dt._asset_by_name(ctx, "generated/6449/freeze-4.10s.png")
    assert hit["storage_key"] == "generated/6449/freeze-0f2f05c43b5d.png"
