from types import SimpleNamespace as NS
from tools_ext import finish_tools as ft


def test_grade_window_applies_nearest_supported_value(monkeypatch):
    saved = []
    ctx = NS(latest_edl=lambda: {"json": {"keep": [[0, 18]]}, "version": 7}, index={})
    monkeypatch.setattr(ft, "_unavailable", lambda kind: "")
    monkeypatch.setattr(ft, "_commit", lambda ctx, ops, desc: saved.extend(ops) or desc)
    result = ft.set_grade_window(ctx, start=0, end=1.97, temperature=-1.5, saturation=.88)
    assert "Applied temperature -1 (requested -1.5)" in result
    assert saved[0]["value"]["temperature"] == -1
    assert saved[0]["value"]["saturation"] == .88
