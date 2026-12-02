"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


def test_lowercase_title_is_drawn_lowercase_and_reported_as_drawn():
    import graphics
    tpl = graphics.TEMPLATES["title"]
    assert tpl["uppercase"] is True
    assert graphics.drawn_text({"text": "just a little vibe"}, tpl) \
        == "just a little vibe"
    assert graphics.drawn_text({"text": "Open the Website"}, tpl) \
        == "OPEN THE WEBSITE"
    assert graphics.drawn_text({"text": "keep me", "uppercase": True}, tpl) \
        == "KEEP ME"
    assert graphics.drawn_text({"text": "Keep Me", "uppercase": False}, tpl) \
        == "Keep Me"
