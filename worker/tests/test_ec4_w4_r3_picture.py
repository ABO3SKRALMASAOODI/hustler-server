"""EDIT-CORE gate W4, round 3 (lane B): delivered-picture defects, at their sources.

p5737: the typeset title lockup (voice staircase_red) set a Tamil title in a Latin display face and
placed every code point on its own, so the page drew Tamil vowel signs and viramas as dotted circles.
"""
import io
import os
import sys
import unicodedata

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import motion_engine                                       # noqa: E402
import motion_templates                                    # noqa: E402
from typeset import layoutdoc, shaping                     # noqa: E402

FPS = 25.0


# ------------------------------------------------------------------ p5737: Tamil in the typeset lockup

TAMIL = "மீடியில் பாக்காதே மேல மட்டும் பாக்காதே காமெரா"


def _typeset(text, voice, dur=3.0):
    words = text.split()
    return {"id": "ts1", "template": "typeset", "start": 0.0, "end": dur,
            "params": motion_templates.normalize_params(
                "typeset", {"text": text, "voice": voice, "verb": "cut", "exit": "hold",
                            "material": "flat"}),
            "reading": {"v": 1, "rows": [[round(0.1 * k, 2) for k in range(len(words))]], "bridges": []},
            "footprint": {"box": [0, 0, 1, 1], "ar": 1080 / 1920, "faces": []}}


def _spec(run):
    f = run["font"]
    return shaping.FontSpec(f["family"], f["weight"], f["style"], f["stretch"], f.get("axes"))


def test_a_tamil_title_is_set_in_a_face_that_holds_and_shapes_every_letter():
    doc = layoutdoc.solve_item(_typeset(TAMIL, "staircase_red"), 1080, 1920, FPS)
    assert doc["runs"]
    for run in doc["runs"]:
        spec = _spec(run)
        assert spec.family == "Noto Sans Tamil", run["font"]
        shaped = shaping.shape(run["text"], spec, run["size_px"])
        font = shaping._font(spec).font
        dotted = font.get_nominal_glyph(0x25CC)
        gids = [gid for gid, *_ in shaped.glyphs]
        assert all(gids), f"{run['text']}: .notdef"
        assert dotted not in gids, f"{run['text']}: a dotted circle"
        # the page places pieces, never a mark apart from its letter
        assert "".join(run["units"]) == run["text"] and len(run["chars_x"]) == len(run["units"])
        assert not any(unicodedata.category(u[0]).startswith("M") for u in run["units"])
    # a Latin title keeps its voice's own face, one piece per letter
    latin = layoutdoc.solve_item(_typeset("look up never down", "staircase_red"), 1080, 1920, FPS)
    assert {r["font"]["family"] for r in latin["runs"]} <= {"League Gothic", "Inter"}
    assert all(r["units"] == list(r["text"]) for r in latin["runs"])


def _ink(png):
    """The type's own pixels: opaque and bright (white or red ink), not its dark drop shadow."""
    from PIL import Image
    px = np.asarray(Image.open(io.BytesIO(png)).convert("RGBA")).astype(int)
    return (px[..., 3] >= 200) & (px[..., :3].max(axis=2) >= 160)


def _outlines(run):
    """SVG path of ``run``'s word shaped whole by HarfBuzz in the run's face, each glyph moved by the
    tracking of the piece it belongs to: the word as it should be drawn."""
    import uharfbuzz as hb
    spec = _spec(run)
    font = hb.Font(hb.Face(hb.Blob.from_file_path(spec.face["path"])))
    if spec.variations:
        font.set_variations(dict(spec.variations))
    buf = hb.Buffer()
    buf.add_str(run["text"])
    buf.guess_segment_properties()
    hb.shape(font, buf, {"kern": True, "liga": True})
    k = run["size_px"] / font.face.upem
    piece_of, i = {}, 0
    for n, u in enumerate(run["units"]):
        for j in range(i, i + len(u)):
            piece_of[j] = n
        i += len(u)
    track = run["tracking_em"] * run["size_px"]
    d, pen = [], 0
    for info, pos in zip(buf.glyph_infos, buf.glyph_positions):
        ox = run["x"] + (pen + pos.x_offset) * k + track * piece_of.get(info.cluster, 0)
        oy = run["y"] - pos.y_offset * k
        d.append(shaping.glyph_path(spec, info.codepoint, run["size_px"], ox, oy))
        pen += pos.x_advance
    return "".join(d)


@pytest.mark.skipif(not motion_engine.available(), reason="needs the motion engine")
def test_the_rendered_tamil_title_is_the_words_shaped_whole():
    """The page's pixels against the words' own outlines shaped whole in the same face: a dotted
    circle, a tofu box or a mark set apart from its letter makes them differ."""
    item = _typeset(TAMIL, "staircase_red")
    job = motion_templates.build_job(item, 1080, 1920, FPS)
    doc = layoutdoc.solve_item(item, 1080, 1920, FPS)
    W, H = doc["canvas"]["w"], doc["canvas"]["h"]
    assert not any(r.get("rot_deg") for r in doc["runs"])
    body = (f"<svg width='{W}' height='{H}' viewBox='0 0 {W} {H}' style='position:absolute;inset:0'>"
            + "".join(f"<path fill='#fff' d='{_outlines(r)}'/>" for r in doc["runs"]) + "</svg>")
    ref = motion_engine.RenderJob(html=motion_engine.build_document(body, duration=3.0, fps=FPS,
                                                                    design_w=W, design_h=H),
                                  out_w=job.out_w, out_h=job.out_h, fps=FPS, duration=3.0)
    got, want = motion_engine.probe([job, ref], [[2.9], [2.9]], budget_s=300, measure=_ink)
    assert not got.get("errors") and not want.get("errors")
    a, b = got["measures"][0], want["measures"][0]
    assert b.sum() > 2000
    iou = (a & b).sum() / max(1, (a | b).sum())
    assert iou >= 0.85, iou


def test_every_motion_page_with_tamil_carries_a_face_for_it():
    """hook_title and the other templates set their own stacks ('<font>', 'Inter Display', ...): the
    Tamil face joins those base families for the characters Inter lacks, only on pages that need it."""
    css = motion_engine._font_css("{\"text\": \"" + TAMIL + "\"}")
    rule = next(r for r in css.split("\n") if "font-family:'Inter Display'" in r and "unicode-range" in r)
    assert "NotoSansTamil" in rule and "U+0B82" in rule and "U+0041" not in rule
    assert "unicode-range" not in motion_engine._font_css("{\"text\": \"plain words\"}")


# ------------------------------------------------------------------ p5725: an idle trim keeps a title's hold

def _titled_clip(path, text):
    """5 s of moving picture, then 5 s of a still dark card (with a large printed title when ``text``)."""
    import subprocess
    font = os.path.join(os.path.dirname(HERE), "motion", "fonts", "Inter-Variable.ttf")
    card = "color=c=0x201810:s=320x568:r=25:d=5"
    draw = (f",drawtext=fontfile='{font}':text='{text}':fontsize=40:fontcolor=0xf0d090:"
            "x=(w-text_w)/2:y=(h-text_h)/2") if text else ""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x568:r=25:d=5",
         "-f", "lavfi", "-i", card, "-filter_complex", f"[1:v]null{draw}[c];[0:v][c]concat=n=2:v=1:a=0[v]",
         "-map", "[v]", "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", str(path)],
        capture_output=True)
    if proc.returncode:
        pytest.skip("this ffmpeg cannot draw text: " + proc.stderr.decode()[-200:])
    return str(path)


def _keep_list(out):
    import json
    return json.loads(out.split("KEEP LIST", 1)[1].split(": ", 1)[1].split("\n", 1)[0])


@pytest.mark.parametrize("text", ["THE BITTER TRUTH", ""])
def test_an_idle_trim_keeps_a_printed_titles_hold(tmp_path, text):
    """p5725: find_activity's keep list ended one second into the end title's still hold, and the
    film showed "الحقيقة المرة" for 0.6 s. A keep that ends inside a measured title hold now carries
    TITLE_HOLD_S of it; a still card with no title is cut as idle picture, as before."""
    from types import SimpleNamespace as NS
    import agent_tools
    import spatial
    src = _titled_clip(tmp_path / "src.mp4", text)
    side = spatial.analyze_video(src, 10.0, str(tmp_path))
    ctx = NS(proxy_path=lambda: src, workdir=str(tmp_path), job={}, db=None, project_id=None,
             editing_metrics={}, index={"spatial": side})
    out = agent_tools.find_activity(ctx)
    keep = _keep_list(out)
    assert keep and keep[0][0] <= 0.5
    if text:
        assert 7.5 <= keep[-1][1] <= 10.0, out
        assert "TITLE HOLDS KEPT" in out
    else:
        assert keep[-1][1] <= 6.5, out
        assert "TITLE HOLDS KEPT" not in out
