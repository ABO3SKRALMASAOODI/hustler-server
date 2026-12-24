"""Patches and overlays keep faces whole (worker/face_guard.py, 14 Nov 2026).

The rectangles are the ones the Gauntlet saw: p5518, where gpt-6.1-sol repainted a logo across the
presenter's eye, and p5533, where a darkening box over the top of the frame dimmed the dancers."""

import agent_tools
import face_guard
from tools_ext import composite_tools

# The presenter of p5518, measured as a face box (source fractions).
FACE = (0.42, 0.13, 0.60, 0.30)
SOL_P5518 = [{"x": 0.4572, "y": 0.1556, "w": 0.2072, "h": 0.1333, "fill": "text"},   # on the eye
             {"x": 0.2303, "y": 0.4019, "w": 0.4375, "h": 0.1907, "fill": "text"},   # chest logo
             {"x": 0.23, "y": 0.92, "w": 0.32, "h": 0.08, "fill": "text"}]          # bottom text


def _measure(faces=(FACE,)):
    seen = []

    def m(t):
        seen.append(t)
        return list(faces)
    m.seen = seen
    return m


class _Ctx:
    def __init__(self):
        self.has_main_video = True
        self.duration = 5.6
        self.writes = []
        self._edl = {"version": 3, "json": {"keep": [[0.0, 5.6]]}}

    def latest_edl(self):
        return self._edl

    def write_edl(self, edl, what):
        self.writes.append((edl, what))
        return f"EDL v3 -> v4: {what}"


def test_a_rectangle_on_the_face_is_split_never_refused_2369():
    ctx = _Ctx()
    items = [dict(r, id=f"er{i}", start=None, end=None) for i, r in enumerate(SOL_P5518, 1)]
    rows, faced = face_guard.erase_split(ctx, items, measure=_measure())
    ids = [r["id"] for r in rows]
    assert "er2" in ids and "er3" in ids
    assert [it["id"] for it, *_rest in faced] == ["er1"]
    face_rows = [r for r in rows if r.get("face")]
    assert len(face_rows) == 1 and face_rows[0]["fill"] == "text"
    zone = faced[0][2]
    for r in rows:
        if r["id"].startswith("er1") and not r.get("face"):
            # off-face pieces never reach into the face zone
            box = (r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])
            assert face_guard.keepout.inter(box, zone) < 1e-6
    line = face_guard.erase_report_line(faced)
    assert "[er1]" in line and "face stays intact" in line and "REJECTED" not in line


def test_p6552_lower_band_over_a_chin_is_erased_off_face_and_face_safe_on_it():
    """#2369: er1 x=0.02 w=0.81 h=0.15 at 45 s, a full-width lower band over a chin."""
    ctx = _Ctx()
    ctx.duration = 60.0
    chin_face = (0.38, 0.52, 0.62, 0.80)
    band = {"id": "er1", "x": 0.02, "y": 0.74, "w": 0.81, "h": 0.15, "fill": "text",
            "start": 44.0, "end": 46.0}
    rows, faced = face_guard.erase_split(ctx, [band], measure=_measure(faces=(chin_face,)))
    assert faced and any(r.get("face") for r in rows)
    off = [r for r in rows if not r.get("face")]
    assert off and sum(r["w"] * r["h"] for r in off) > 0.5 * band["w"] * band["h"]


def test_erase_region_writes_every_rectangle_and_reports_the_face(monkeypatch):
    ctx = _Ctx()
    passes = []
    monkeypatch.setattr(face_guard, "_measure", lambda c, **k: _measure())
    monkeypatch.setattr(agent_tools, "_apply_patches",
                        lambda c, items, what, drop=None: passes.append(items)
                        or f"EDL v3 -> v4: {what}")
    r = agent_tools.erase_region(ctx, regions=SOL_P5518)
    assert r.startswith("EDL v") and "FACE-SAFE ERASE" in r
    assert len(passes) == 1 and any(it.get("face") for it in passes[0])
    r = agent_tools.erase_region(ctx, **{k: SOL_P5518[0][k] for k in ("x", "y", "w", "h")})
    assert r.startswith("EDL v") and "REJECTED" not in r


def test_no_face_or_no_footage_changes_nothing(monkeypatch):
    ctx = _Ctx()
    passes = []
    monkeypatch.setattr(agent_tools, "_apply_patches",
                        lambda c, items, what, drop=None: passes.append(items)
                        or f"EDL v3 -> v4: {what}")
    monkeypatch.setattr(face_guard, "_measure", lambda c, **k: _measure(faces=()))
    assert agent_tools.erase_region(ctx, regions=SOL_P5518).startswith("EDL v")
    monkeypatch.setattr(face_guard, "_measure", lambda c, **k: None)   # cannot decode here
    r = agent_tools.erase_region(ctx, regions=SOL_P5518)
    assert r.startswith("EDL v") and "FACE-SAFE" not in r
    assert [len(p) for p in passes] == [3, 3]


def test_a_window_is_measured_inside_itself():
    times = face_guard.sample_times(1.0, 2.0, 5.6)
    assert len(times) == 3 and all(1.0 <= t <= 2.0 for t in times)
    assert len(face_guard.sample_times(None, None, 60.0)) == face_guard.SAMPLES


def test_the_censor_tool_stays_the_one_that_may_cover_a_face(monkeypatch):
    """blur_region is the tool a customer's "blur my kid's face" calls for (its own contract), so
    it is not measured; the region effects and the repaints are."""
    ctx = _Ctx()
    monkeypatch.setattr(face_guard, "_measure", lambda c, **k: _measure())
    r = agent_tools.blur_region(ctx, x=0.4, y=0.1, w=0.25, h=0.25)
    assert r.startswith("EDL v") and len(ctx.writes) == 1


def test_a_darkening_box_over_people_is_refused_unless_asked(monkeypatch):
    commits = []
    monkeypatch.setattr(composite_tools, "_executor_refusal", lambda: None)
    monkeypatch.setattr(composite_tools, "_latest", lambda c: {"keep": [[0, 24.8]], "fx": []})
    monkeypatch.setattr(composite_tools, "_flash_notice", lambda edl, item: "")
    monkeypatch.setattr(composite_tools._write, "commit",
                        lambda c, ops, what: commits.append(ops) or f"EDL v1 -> v2: {what}")
    monkeypatch.setattr(composite_tools, "_done", lambda res, notes=None: res)
    monkeypatch.setattr(composite_tools, "_notes", lambda *a, **k: None)
    hits = []
    monkeypatch.setattr(face_guard, "output_hit",
                        lambda c, edl, box, s, e: hits.append(box) or {"hit": True, "when": (0.0, 24.8)})
    r = composite_tools.add_region_effect(object(), "exposure", "rect:0,0,1,0.7", 0, 24.8, ev=-1.5)
    assert r.startswith("REJECTED") and "add_subject_effect" in r and not commits
    assert hits == [(0.0, 0.0, 1.0, 0.7)]
    r = composite_tools.add_region_effect(object(), "exposure", "rect:0,0,1,0.7", 0, 24.8, ev=-1.5,
                                          on_face=True)
    assert r.startswith("EDL v") and len(commits) == 1
    # the 'face' region is the explicit choice, never measured against itself
    r = composite_tools.add_region_effect(object(), "mono", "face", 0, 5)
    assert r.startswith("EDL v") and len(hits) == 1


def test_p6734_burned_subtitles_over_the_speaker_are_erased_not_refused(monkeypatch):
    """#77 / #2369, p6734 (10 Dec): "just remove text" on a square clip whose burned-in subtitle band
    (measured by find_burned_text) crosses the speaker's chin at 2.46 s. erase_region answered
    REJECTED and the customer was told it could not be done, twice. Now the band is written: the part
    off the face as asked, the part on it face-safe, and the result reports it."""
    ctx = _Ctx()
    ctx.duration = 29.6
    passes = []
    monkeypatch.setattr(face_guard, "_measure",
                        lambda c, **k: _measure(faces=((0.36, 0.14, 0.64, 0.52),)))
    monkeypatch.setattr(agent_tools, "_apply_patches",
                        lambda c, items, what, drop=None: passes.append(items)
                        or f"EDL v20 -> v21: {what}")
    r = agent_tools.erase_region(ctx, x=0.287, y=0.45, w=0.4315, h=0.1278, start=1.02, end=18.32,
                                 fill="text")
    assert r.startswith("EDL v") and "REJECTED" not in r and "NOT REPAINTED" not in r
    assert "FACE-SAFE ERASE" in r
    rows = passes[0]
    assert any(row.get("face") for row in rows) and any(not row.get("face") for row in rows)
    # every row stays inside the asked band and its window
    for row in rows:
        assert row["x"] >= 0.287 - 1e-6 and row["x"] + row["w"] <= 0.287 + 0.4315 + 1e-3
        assert row["y"] >= 0.45 - 1e-6 and row["y"] + row["h"] <= 0.45 + 0.1278 + 1e-3
        assert (row["start"], row["end"]) == (1.02, 18.32)
