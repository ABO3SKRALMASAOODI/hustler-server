"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


def test_motion_template_near_name_and_text_fields_are_carried():
    # p6460 (#2159): 'chapter' refused, then chapter_title {text, eyebrow}
    # refused "needs 'title'".
    import motion_templates as mt
    assert mt.resolve("chapter") == (
        "chapter_title", "template 'chapter' resolved to 'chapter_title'")
    assert mt.resolve("chapter_title") == ("chapter_title", None)
    params, notes = mt.adapt_params(
        "chapter_title", {"text": "Open the website", "eyebrow": "STEP 01"})
    clean = mt.check_params("chapter_title", params)
    assert clean["title"] == "Open the website"
    assert clean["label"] == "STEP 01"
    assert notes == ["text → title", "eyebrow → label"]
    # A caller who used the template's own fields is untouched.
    same, none = mt.adapt_params("chapter_title", {"title": "Go"})
    assert same == {"title": "Go"} and none == []
