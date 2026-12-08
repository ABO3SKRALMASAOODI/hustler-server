"""p6662 (#2711): set_background radial_blur with colour2 was REJECTED
"colour2 and angle belong to a gradient"; the field is dropped and named."""
import schemas
from tests.w0c_support import tool_context
from tools_ext import subject_tools


def test_fields_a_kind_does_not_draw_are_dropped(monkeypatch):
    import remote
    monkeypatch.setattr(remote, "executor_supports", lambda f, **k: True)
    ctx, fake = tool_context(schemas.default_edl(40.0), duration=40.0)
    out = subject_tools.set_background(ctx, "radial_blur", 0, 40,
                                       colour="#d9a25b", colour2="#0d1424")
    assert out.startswith("EDL v"), out
    assert "Dropped colour2" in out
    bg = [f for f in fake.rows[-1]["json"]["fx"] if f.get("type") == "background"][0]
    assert bg["kind"] == "radial_blur" and bg.get("colour2") is None
