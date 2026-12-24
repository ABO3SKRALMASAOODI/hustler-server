"""p6780 (#3003, #3004): "remove the strange jokes" was recorded with no line named, the editor trimmed a few seconds
per turn for 45 minutes and went under the customer's own 7 min floor. The ledger now reads what the viewer hears,
names each line a removal ask means, and keeps an earlier limit as an open ask."""
from types import SimpleNamespace as NS

from score import asks


def test_the_ledger_reads_the_films_speech_and_is_told_to_name_the_lines(monkeypatch):
    seen = {}

    def fake(ctx, name, schema, system, content, max_tokens=4000, **kw):
        seen["system"], seen["content"] = system, content
        return {"lang": "ru", "asks": [{"id": "a1", "said": "убери странные шутки", "want": "jokes gone", "kind": "edit", "span": "part", "cut": "none", "length": "none", "items": [], "how": "look", "where": "[10.0-12.3] а вот ещё шутка", "pass": "gone", "otherwise": "", "devices": []}]}, {"usd": 0.0, "s": 0.1, "model": "m"}
    monkeypatch.setattr(asks, "_call", fake)
    words = [{"w": w, "t0": 10.0 + 0.4 * k, "t1": 10.3 + 0.4 * k} for k, w in enumerate("а вот ещё шутка про кота".split())]
    edl = {"keep": [[0.0, 60.0]]}
    ctx = NS(latest_edl=lambda: {"version": 3, "json": edl}, index={"video": {"duration": 60}, "words": words}, duration=60.0)
    asks.build(ctx, "убери странные шутки", edl=edl)
    assert "What the viewer hears" in seen["content"] and "шутка про кота" in seen["content"]
    assert "names them" in seen["system"] and "still holds" in seen["system"]
