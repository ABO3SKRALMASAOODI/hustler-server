"""p6780 (#3004): the no-progress note reached a Russian customer in English. Product lines are rewritten into the
customer's language; any failure sends the line as it was."""
from types import SimpleNamespace as NS

import llm
import reply_language


def _resp(text):
    return NS(choices=[NS(message=NS(content=text))], usage=None)


def test_a_product_line_is_put_in_the_customers_language(monkeypatch):
    seen = {}

    def fake(client, model, messages, **kw):
        seen["payload"] = messages[1]["content"]
        return _resp("Я остановился: правка больше не продвигалась. Изменения сохранены.")
    monkeypatch.setattr(llm, "create_with_dialect", fake)
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    out = reply_language.in_customer_language(object(), "m", ["убери странные шутки"],
                                              "I stopped because the edit was no longer making progress.")
    assert out.startswith("Я остановился") and "убери странные шутки" in seen["payload"]


def test_a_failure_sends_the_line_unchanged(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("provider down")
    monkeypatch.setattr(llm, "create_with_dialect", boom)
    line = "I stopped because the edit was no longer making progress."
    assert reply_language.in_customer_language(object(), "m", ["привет"], line) == line
    assert reply_language.in_customer_language(None, "m", ["привет"], line) == line
