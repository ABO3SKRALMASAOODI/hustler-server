"""#2688 (p6660, a payer): the quantity step of a website demo failed four
times: {"do": "fill", "label": "Количество серий", "value": "2"} was "not a
step", and a type step without a CSS selector was refused."""
import time

import pytest

import webrecord

PAGE = """<html><body style="font:16px sans-serif">
<div>Светло-коричневый</div>
<div class="row"><span>Количество серий</span>
<input type="number" value="1" style="width:80px"></div>
<label for="n">Комментарий</label><input id="n" type="text">
<button>Добавить в список</button></body></html>"""


def test_fill_label_value_is_a_type_step():
    out = webrecord._norm_steps([
        {"do": "fill", "label": "Количество серий", "value": "2"},
        {"do": "type", "text": "2"},
        {"do": "input", "text": "Комментарий", "value": "оптом"}])
    assert [s["do"] for s in out] == ["type", "type", "type"]
    assert out[0]["field"] == "Количество серий" and out[0]["text"] == "2"
    assert "field" not in out[1] and out[1]["text"] == "2"
    assert out[2]["field"] == "Комментарий" and out[2]["text"] == "оптом"
    with pytest.raises(webrecord.WebRecordError):
        webrecord._norm_steps([{"do": "type", "field": "password",
                                "text": "x"}])


def _session():
    sync = pytest.importorskip("playwright.sync_api")
    pw = sync.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:  # noqa: BLE001
        pw.stop()
        pytest.skip(f"no chromium: {exc}")
    page = browser.new_page(viewport={"width": 800, "height": 600})
    page.set_content(PAGE)
    return pw, browser, page


def test_a_field_named_by_its_text_label_is_replaced_not_appended():
    pw, browser, page = _session()
    try:
        sess = webrecord._Session(page, time.time() + 60, (800, 600))
        for step in webrecord._norm_steps([
                {"do": "fill", "label": "Количество серий", "value": "2"},
                {"do": "type", "field": "Комментарий", "text": "оптом"}]):
            getattr(sess, "do_type")(step)
        assert page.locator("input[type=number]").input_value() == "2"
        assert page.locator("#n").input_value() == "оптом"
        assert not sess.problems, sess.problems
    finally:
        browser.close()
        pw.stop()
