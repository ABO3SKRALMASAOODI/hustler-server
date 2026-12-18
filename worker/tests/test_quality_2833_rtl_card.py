"""#2833 (p6700): an Arabic keyword in a glass card sat hard left of the card
(the template's text had no direction). Text made by the motion runtime takes
its direction from its own first strong letter, so RTL lines align right."""
import pytest

import motion_engine
import motion_templates


def _page():
    if not motion_engine.available():
        pytest.skip("no motion browser")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        pytest.skip("no playwright")
    return sync_playwright


def _title_offsets(title):
    sp = _page()
    params = motion_templates.check_params(
        "glass_card", {"title": title, "width": 0.46, "x": 0.5, "y": 0.5})
    doc = motion_engine.build_document(
        motion_engine.template_body("glass_card"), params=params,
        duration=2.5, fps=30)
    with sp() as p:
        b = p.chromium.launch(args=motion_engine.CHROME_ARGS)
        try:
            pg = b.new_page(viewport={"width": 1080, "height": 1920})
            pg.set_content(doc)
            return pg.evaluate("""() => {
                const t = document.querySelector('.gt'), c = document.querySelector('#gc');
                const r = document.createRange(); r.selectNodeContents(t);
                const tr = r.getBoundingClientRect(), cr = t.getBoundingClientRect();
                return {dir: getComputedStyle(t).direction,
                        left: tr.left - cr.left, right: cr.right - tr.right};
            }""")
        finally:
            b.close()


def test_an_arabic_card_title_reads_from_the_right():
    ar = _title_offsets("تطبيقات")
    assert ar["dir"] == "rtl" and ar["right"] < 2 and ar["left"] > 20, ar


def test_a_latin_card_title_still_reads_from_the_left():
    en = _title_offsets("apps")
    assert en["dir"] == "ltr" and en["left"] < 2 and en["right"] > 20, en
