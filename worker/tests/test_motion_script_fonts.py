"""Script faces reach a motion page only when it needs them (round 6)."""
import motion_engine as M


def test_a_latin_page_carries_no_script_faces_and_a_thai_page_carries_thai():
    latin = M._font_css('{"t":"hello"}')
    assert "Noto Sans Thai" not in latin and "Noto Sans JP" not in latin and "Noto Sans SC" not in latin
    thai = M._font_css('{"t":"ความละเอียด"}')
    assert "Noto Sans Thai" in thai and "Noto Sans JP" not in thai
    named = M._font_css("font-family:'Noto Sans JP'")
    assert "Noto Sans JP" in named
    assert "Noto Sans Thai" in M._font_css(None)          # no page text: every face, as before
