"""Raj Shamani 09 remake, 10 Dec 2026: a build that fetched photographs has the worker's llm under the name 'llm'
(no ask), and the past reading stopped the score stage on every first build. It reads with the shell's own model."""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(__file__))


def test_the_past_reading_asks_the_shell_model_even_when_the_workers_llm_holds_the_name(monkeypatch):
    import wf1_past
    monkeypatch.setitem(sys.modules, "llm", types.ModuleType("llm"))          # the worker's llm: no ask
    ask = wf1_past.shell_ask()
    assert callable(ask) and ask is sys.modules["valmera_shell_llm"].ask
