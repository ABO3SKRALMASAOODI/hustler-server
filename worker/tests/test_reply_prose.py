from score.asks import _reply_prose


def test_checker_paragraphs_and_line_end_delimiters():
    assert _reply_prose(r"Saved.\n\nपूरी जाँच अधूरी है।  ','") == "Saved.\n\nपूरी जाँच अधूरी है।"
    assert _reply_prose(r"Use C:\new and the ',' separator.") == r"Use C:\new and the ',' separator."
