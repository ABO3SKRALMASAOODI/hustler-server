"""#2753 (p6749, p6751, 11 Dec; p6742 the same family): the ask check's
``line`` came back from the model with serialisation debris, and the line
went into the customer's reply verbatim. Every string of the model's answer
is repaired where it is read."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pytest  # noqa: E402

from score import asks  # noqa: E402

KEYS = asks.schema_keys(asks.CHECK_SCHEMA)


@pytest.mark.parametrize("raw,clean", [
    ("Please upload the fake edit to match it.','", "Please upload the fake edit to match it."),   # p6749
    ("the garbage-toss shot was not found.## ','", "the garbage-toss shot was not found."),       # p6751
    ("as you asked.','", "as you asked."),                                                     # p6751
    ("so the film is silent.]", "so the film is silent."),                                     # p6742
    ("a clean preview yet.}]", "a clean preview yet."),
    ("kept [a1] as is.", "kept [a1] as is."),
    ("written in C#.", "written in C#."),
    ("Plain text.", "Plain text."),
])
def test_the_line_reaches_the_reply_clean(raw, clean):
    value, cut = asks.repair_strings({"asks": [{"id": "a1", "line": raw}]}, KEYS)
    assert value["asks"][0]["line"] == clean
    assert cut == (raw != clean)
