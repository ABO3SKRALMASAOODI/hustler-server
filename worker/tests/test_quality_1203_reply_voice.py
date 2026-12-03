"""#1881 p6508: the reply the customer saw opened with the correction step's
own audit text ("The reply claims the free trial ran out ..., but the checker
found ..."). The step returned a whole rewritten reply; now it returns
sentence-scoped corrections (24498d45) written in the editor's voice, and the
editor's reply is kept around them."""

import os
import sys
from types import SimpleNamespace as NS

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from score import asks                                        # noqa: E402

DRAFT = ("The free trial ran out, so the request stopped partway. "
         "The edit runs 43 seconds with no long pauses.")


def test_p6508_only_the_contradicted_words_change(monkeypatch):
    ctx = NS(verification_request="LinkedIn brief ... keep 54 s",
             retained_reply_facts={"description": "Restored 11.6s, kept 43.3s"})

    def model(_ctx, name, schema, system, content, **kw):
        props = schema["properties"]["corrections"]["items"]["properties"]
        assert "editor speaking to the customer" in props["replacement"]["description"]
        assert "never a remark about the reply" in system
        return {"corrections": [{
            "original": "The free trial ran out, so the request stopped partway.",
            "replacement": "Your 43-second edit is rendered with every change applied."}],
            "missing": [], "addition": ""}, {}
    monkeypatch.setattr(asks, "_call", model)
    out = asks.true_reply(ctx, {}, {"asks": [{"id": "a1", "state": "done",
                                               "seen": "43.3 s, edits applied"}]}, DRAFT)
    assert out == ("Your 43-second edit is rendered with every change applied. "
                   "The edit runs 43 seconds with no long pauses.")


def test_a_correction_that_quotes_nothing_in_the_reply_changes_nothing(monkeypatch):
    ctx = NS(verification_request="x", retained_reply_facts={})
    monkeypatch.setattr(asks, "_call", lambda *a, **k: ({"corrections": [{
        "original": "The reply claims X", "replacement": "audit"}],
        "missing": [], "addition": ""}, {}))
    out = asks.true_reply(ctx, {}, {"asks": [{"id": "a1", "state": "done",
                                               "seen": "y"}]}, DRAFT)
    assert out == DRAFT
