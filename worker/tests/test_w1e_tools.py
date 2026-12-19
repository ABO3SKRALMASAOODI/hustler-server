"""Track 1E department verbs (compositing): what each writes, what it
refuses, and that a verb writes EXACTLY what the equivalent apply_edit_batch
operation writes (one validation path, INTERFACES_W1 §5). Budgets of the
department's catalog share are pinned here too."""

import copy
import json
import os
import shutil
import subprocess
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agent_tools  # noqa: E402
import db as dbx  # noqa: E402
import edit_batch  # noqa: E402
import gradewin  # noqa: E402
import lutlib  # noqa: E402
import schemas  # noqa: E402
import storage  # noqa: E402
import tools_ext  # noqa: E402
from tools_ext import finish_tools as ft  # noqa: E402

DUR = 30.0
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"),
                                  reason="needs ffmpeg")


class FakeDB:
    def __init__(self, keys=()):
        self.keys = {k: {"storage_key": k, "duration_s": None}
                     for k in keys}
        self.assets = []
        self.latest = {}

    def run(self, fn, *a, **kw):
        if fn is edit_batch.project_media_keys:
            return dict(self.keys)
        if fn is dbx.insert_asset:
            _pid, kind, key = a[:3]
            self.assets.append({"kind": kind, "key": key, **kw})
            self.keys[key] = {"storage_key": key, "duration_s": None}
            return len(self.assets)
        if fn is dbx.latest_asset:
            return self.latest.get(a[1])
        raise AssertionError(f"unexpected db call {fn}")


class Ctx:
    def __init__(self, tmp, edl=None, keys=(), proxy=None):
        self.db = FakeDB(keys)
        self.project_id = 7
        self.workdir = str(tmp)
        self.duration = DUR
        self.has_main_video = True
        self._edl = edl or _base()
        self.version = 3
        self.writes = []
        self._proxy = proxy
        self.index = {"video": {"fps": 29.97, "duration": DUR}}

    def latest_edl(self):
        return {"version": self.version, "json": copy.deepcopy(self._edl)}

    def write_edl(self, edl, desc):
        self.writes.append((edl, desc))
        self._edl = edl
        self.version += 1
        return f"EDL v{self.version - 1} -> v{self.version}: {desc}"

    def proxy_path(self):
        return self._proxy


def _base():
    edl = schemas.default_edl(DUR)
    edl["keep"] = [[0.0, 10.0], [12.0, 30.0]]
    edl["captions"] = {"mode": "from_transcript",
                       "style": {"highlight_color": "#E9B44C"}}
    return schemas.validate_edl(edl, DUR).model_dump()


@pytest.fixture(autouse=True)
def no_executor(monkeypatch):
    import remote
    monkeypatch.setattr(remote, "executor_supports", lambda f, **k: True)


@pytest.fixture
def uploads(monkeypatch, tmp_path):
    store = {}

    def upload_file(path, key, ctype=None):
        dst = tmp_path / ("store_" + key.replace("/", "_"))
        shutil.copy(path, dst)
        store[key] = str(dst)

    def download_to(key, local):
        shutil.copy(store[key], local)

    def object_bytes(key):
        p = store.get(key)
        return os.path.getsize(p) if p and os.path.exists(p) else None
    monkeypatch.setattr(storage, "upload_file", upload_file)
    monkeypatch.setattr(storage, "download_to", download_to)
    monkeypatch.setattr(storage, "object_bytes", object_bytes)
    monkeypatch.setattr(storage, "presign_get",
                        lambda key, expires=0: store.get(key, "/nonexistent"))
    return store


# ── registration and budgets ─────────────────────────────────────────────

def test_the_verbs_are_registered_in_compositing():
    for v in ft.VERBS:
        assert v in agent_tools.TOOLS, v
        assert v in agent_tools.TOOL_DOMAINS["compositing"]
        assert v in tools_ext.EXT_TOOL_NAMES
    assert ft.WRITE_TOOLS <= agent_tools.WRITE_TOOLS
    assert "make_variant_set" not in ft.WRITE_TOOLS


def test_catalog_budgets(monkeypatch):
    # The web-SFX chain's bytes are their own share since the owner's 13 Nov
    # rule turned it on (#916, tests/test_fixer_1116_web_sfx.py caps it);
    # this budget is measured without it.
    import config as _cfg
    monkeypatch.setattr(_cfg, "WEB_SFX_ENABLED", False)
    names = list(ft.TOOL_SPECS)
    compact = agent_tools.openai_tools("x", compact=True, names=names)
    size = len(json.dumps(compact, separators=(",", ":")))
    assert size <= 5000, size                      # 1E's compositing share
    for name, (_fn, desc, _props) in ft.TOOL_SPECS.items():
        assert len(desc) <= 900, name
    core = tools_ext.core_names(agent_tools.TOOLS)
    cat = agent_tools.openai_tools("any-model", compact=True, names=core)
    # 18 Dec 2026 (#3328 #879): set_frame's `source` crop and `narrate` (the
    # only ways to cut part of the upload away and to speak a script) take it
    # to tests/test_agent_latency.py's core pin
    assert len(json.dumps(cat, separators=(",", ":"))) < 83_000


# ── verb == batch ────────────────────────────────────────────────────────

def _batch(edl, ops, keys=()):
    return edit_batch.apply_batch(edl, ops, DUR, set(keys))


def test_set_grade_window_writes_what_the_batch_writes(tmp_path):
    ctx = Ctx(tmp_path)
    out = ft.set_grade_window(ctx, start=0, end=9.9, saturation=0,
                              ramp_out_f=3)
    assert out.startswith("EDL v3 -> v4"), out
    verb_edl = ctx.writes[-1][0]
    item = verb_edl["fx"][0]
    assert item["id"] == "gw1" and item["device"] == "grade_section"
    op = {"action": "upsert", "layer": "fx", "id": "gw1", "value": {
        "id": "gw1", "type": "grade_window", "stage": "world", "start": 0.0,
        "end": 9.9, "saturation": 0.0, "ramp_out_f": 3,
        "device": "grade_section"}}
    assert _batch(_base(), [op]) == verb_edl


def test_grade_refusals(tmp_path):
    ctx = Ctx(tmp_path)
    assert ft.set_grade_window(ctx, start=5, end=5).startswith("REJECTED")
    assert "changes at least one" in ft.set_grade_window(ctx, start=1, end=2)
    assert not ctx.writes
    # #2177: a value past its range is clamped and reported, not refused
    out = ft.set_grade_window(ctx, start=1, end=2, saturation=5)
    assert out.startswith("EDL") and "saturation 5 -> 2" in out


def test_brand_protection_takes_the_look_accent(tmp_path):
    ctx = Ctx(tmp_path)
    ft.set_grade_window(ctx, split_tone={"shadows": "#1f4e79",
                                         "highlights": "accent"},
                        protect=["skin", "brand"])
    item = ctx.writes[-1][0]["fx"][0]
    assert item["brand_hue"] == "#e9b44c"
    assert item["split_tone"]["highlights"] == "#e9b44c"
    assert item["device"] == "grade_split_tone"
    assert item["start"] == 0.0 and item["end"] == pytest.approx(28.0)


def test_isolate_colour(tmp_path, monkeypatch):
    ctx = Ctx(tmp_path)
    out = ft.isolate_colour(ctx, hue="#C8202A", start=2, end=8,
                            tolerance=0.1)
    assert out.startswith("EDL"), out
    item = ctx.writes[-1][0]["fx"][0]
    assert item["isolate"]["hue"] == "#c8202a"
    assert item["device"] == "grade_isolate_hue"
    monkeypatch.setattr(gradewin, "auto_key",
                        lambda c, s, e, col=None: (col or "#b03030", 0.05,
                                                   0.06))
    out = ft.isolate_colour(ctx, start=2, end=8, keep_skin=True)
    assert "(auto: #b03030, key +-9 deg)" in out
    it2 = ctx.writes[-1][0]["fx"][1]
    assert it2["protect"] == ["skin"]
    assert it2["isolate"]["tolerance"] == 0.05
    monkeypatch.setattr(gradewin, "auto_key",
                        lambda c, s, e, col=None: (None, None, None))
    assert ft.isolate_colour(ctx).startswith("REJECTED")
    if "subject" not in schemas.FX_TYPES:
        assert ft.isolate_colour(ctx, keep="subject").startswith(
            "UNAVAILABLE")
    assert ft.isolate_colour(ctx, keep="sky").startswith("REJECTED")


def test_a_render_service_without_the_type_refuses_the_write(tmp_path,
                                                             monkeypatch):
    import remote
    monkeypatch.setattr(remote, "executor_supports", lambda f, **k: False)
    ctx = Ctx(tmp_path)
    assert ft.add_finish(ctx, "crt", 1, 2).startswith("UNAVAILABLE")
    assert ft.set_grade_window(ctx, saturation=0).startswith("UNAVAILABLE")
    assert not ctx.writes


def test_add_finish_and_remove(tmp_path):
    ctx = Ctx(tmp_path)
    out = ft.add_finish(ctx, "pixel_stretch", 3, 3.4, origin=0.55,
                        direction="left")
    assert out.startswith("EDL"), out
    item = ctx.writes[-1][0]["fx"][0]
    assert item["device"] == "finish_pixel_stretch"
    assert item["stage"] == "pre_captions"
    op = {"action": "upsert", "layer": "fx", "id": item["id"],
          "value": {k: v for k, v in item.items()}}
    assert _batch(_base(), [op])["fx"][0] == item
    assert ft.add_finish(ctx, "hologram").startswith("REJECTED")
    assert "palette for thermal" in ft.add_finish(ctx, "thermal", 1, 2,
                                                  palette="sepia")
    ft.add_finish(ctx, "thermal", 4, 4.1, matte_weighted=True)
    ids = [i["id"] for i in ctx._edl["fx"]]
    before = list(ctx._edl["fx"])
    assert "already absent" in ft.remove_finish(ctx, ids="nope")
    assert ctx._edl["fx"] == before
    out = ft.remove_finish(ctx, ids=ids)
    assert out.startswith("EDL") and ctx._edl["fx"] == []
    assert schemas.edl_signature(ctx._edl) == schemas.edl_signature(_base())


def test_remove_finish_refuses_other_tracks_items(tmp_path):
    edl = _base()
    edl["fx"] = []
    ctx = Ctx(tmp_path, edl=edl)
    ft.add_finish(ctx, "film", 1, 3)
    ctx._edl["fx"].append({"id": "zz", "type": "accent"})
    assert "not a grade window or finish" in ft.remove_finish(ctx, ["zz"])


# ── LUTs ─────────────────────────────────────────────────────────────────

def _warm_cube(path, n=9):
    t = lutlib.identity(n).table * np.array([1.0, 0.92, 0.8],
                                            dtype=np.float32)
    with open(path, "w") as f:
        f.write(lutlib.cube_text(lutlib.Lut(t, title="warm")))
    return path


def test_import_lut_from_a_project_asset(tmp_path, uploads):
    src = _warm_cube(str(tmp_path / "warm.cube"))
    uploads["media/7/warm.cube"] = src
    ctx = Ctx(tmp_path, keys=["media/7/warm.cube"])
    out = ft.import_lut(ctx, asset_key="media/7/warm.cube", start=1, end=9,
                        strength=0.7)
    assert out.startswith("EDL") and "9^3 (3d)" in out, out
    item = ctx.writes[-1][0]["fx"][0]
    key = item["lut"]["asset_key"]
    assert key.startswith("generated/7/lut-") and key.endswith(".cube")
    assert item["lut"] == {"asset_key": key, "strength": 0.7,
                           "origin": "import", "match_t": None}
    asset = ctx.db.assets[-1]
    assert asset["kind"] == "sheet" and asset["meta"]["lut"] is True
    back = lutlib.parse_cube(open(uploads[key]).read())
    assert back.size == 9


def test_import_lut_refusals(tmp_path, uploads):
    bad = tmp_path / "bad.cube"
    bad.write_text("LUT_3D_SIZE 99\n")
    uploads["media/7/bad.cube"] = str(bad)
    ctx = Ctx(tmp_path, keys=["media/7/bad.cube"])
    assert "outside 2..65" in ft.import_lut(ctx, asset_key="media/7/bad.cube")
    assert "not in this project" in ft.import_lut(ctx, asset_key="x/y.cube")
    assert ft.import_lut(ctx).startswith("REJECTED")
    assert not ctx.writes


def test_import_lut_never_fetches_a_video_named_by_mistake(tmp_path, uploads,
                                                          monkeypatch):
    """A project video passed as the LUT is refused on its size, before a
    byte is downloaded; a batch cannot name a non-.cube asset as a LUT, so
    a render never fetches one either."""
    big = tmp_path / "talk.mp4"
    with open(big, "wb") as f:
        f.truncate(ft.LUT_MAX_BYTES + 1)
    uploads["media/7/talk.mp4"] = str(big)
    fetched = []
    monkeypatch.setattr(storage, "download_to",
                        lambda key, local: fetched.append(key))
    ctx = Ctx(tmp_path, keys=["media/7/talk.mp4"])
    out = ft.import_lut(ctx, asset_key="media/7/talk.mp4")
    assert "larger than 16 MB" in out and not fetched and not ctx.writes
    import edit_batch as eb
    with pytest.raises(ValueError, match=".cube asset"):
        eb.apply_batch(_base(), [{"action": "upsert", "layer": "fx",
                                  "id": "g", "value": {
            "id": "g", "type": "grade_window", "stage": "world",
            "start": 1.0, "end": 2.0,
            "lut": {"asset_key": "media/7/talk.mp4"}}}], DUR,
            {"media/7/talk.mp4"})


def test_match_grade_bakes_a_cube_that_closes_the_gap(tmp_path, uploads,
                                                      monkeypatch):
    rng = np.random.default_rng(5)
    hero = (rng.random((80, 120, 3)) * 200 + 20).astype(np.uint8)
    warm = np.clip(hero * np.array([1.1, 0.95, 0.8]), 0, 255).astype(
        np.uint8)

    def frames(ctx, edl, times):
        return [hero if t >= 20 else warm for t in times]
    monkeypatch.setattr(ft, "_frames", frames)
    ctx = Ctx(tmp_path)
    out = ft.match_grade(ctx, hero_t=25, start=0, end=9.9)
    assert out.startswith("EDL"), out
    before, after = (float(x) for x in out.split("dE ")[1].rstrip(")")
                     .split(" -> "))
    assert after < before / 3, out
    item = ctx.writes[-1][0]["fx"][0]
    assert item["lut"]["origin"] == "match" and item["lut"]["match_t"] == 25
    assert item["device"] == "grade_shot_match"
    assert "outside the section" in ft.match_grade(ctx, hero_t=5, start=0,
                                                   end=9.9)


# ── auto hue on real frames (proxy decoding) ─────────────────────────────

@needs_ffmpeg
def test_auto_hue_finds_the_subjects_colour_not_the_skin(tmp_path):
    proxy = str(tmp_path / "proxy.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=0x606060:s=320x180:r=25:d=6",
                    "-vf", "drawbox=x=110:y=40:w=100:h=40:color=0xe0ac8c:"
                    "t=fill,drawbox=x=100:y=95:w=120:h=85:color=0xb8202a:"
                    "t=fill,drawbox=x=0:y=0:w=60:h=60:color=0x2050c8:t=fill",
                    "-pix_fmt", "yuv420p", proxy], check=True)
    edl = _base()
    edl["keep"] = [[0.0, 6.0]]
    ctx = Ctx(tmp_path, edl=edl, proxy=proxy)
    ctx.duration = 6.0
    got = gradewin.auto_hue(ctx, 0.5, 4.0)
    r, g, b = lutlib.hex_rgb(got)
    assert r > 150 and g < 70 and b < 80, got


# ── variants through the verb ────────────────────────────────────────────

@needs_ffmpeg
def test_make_variant_set_uploads_registered_stills(tmp_path, uploads):
    proxy = str(tmp_path / "proxy.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=s=480x270:r=25:d=6", "-pix_fmt", "yuv420p",
                    proxy], check=True)
    edl = _base()
    edl["keep"] = [[1.0, 6.0]]
    ctx = Ctx(tmp_path, edl=edl, proxy=proxy)
    ctx.duration = 6.0
    out = ft.make_variant_set(ctx, t=2.0)
    assert out.startswith("Made 5 registered variant stills"), out
    assert "source 3.00s" in out and "proxy frame" in out
    kinds = [a["meta"]["variant"] for a in ctx.db.assets]
    assert kinds == ["photo", "negative", "line", "blueprint", "thermal"]
    assert all(a["kind"] == "image_ref" for a in ctx.db.assets)
    assert not ctx.writes                           # places nothing
    # the same frame and kinds again: the same keys, no duplicate images
    again = ft.make_variant_set(ctx, t=2.0)
    assert again.splitlines()[1:6] == out.splitlines()[1:6]
    assert len(ctx.db.assets) == 5
    assert ft.make_variant_set(ctx, t=2, kinds=["hologram"]).startswith(
        "REJECTED")
    assert "at most" in ft.make_variant_set(ctx, t=2, kinds=list(
        "photo negative line blueprint thermal xray solarise".split()))


def test_section_edges_snap_onto_the_cut_frame(tmp_path):
    """A cut at program 3.99 s (29.97 fps) is first shown on frame 120
    (ceil 119.58); round(3.99 * 29.97) = 120 too, but 7.99 -> frame 239.46:
    round = 239, the block starts on 240. A section given the cut's own
    second must start ON the cut frame."""
    import fxprims
    import renderer
    edl = _base()
    edl["keep"] = [[0.0, 3.99], [5.0, 9.0], [12.0, 20.0]]
    edl = schemas.validate_edl(edl, DUR).model_dump()
    ctx = Ctx(tmp_path, edl=edl)
    ft.set_grade_window(ctx, start=3.99, end=7.99, saturation=0)
    it = ctx.writes[-1][0]["fx"][0]
    for t, cut in ((it["start"], 3.99), (it["end"], 7.99)):
        assert fxprims.frame_at(t, 29.97) == renderer.first_frame_at(
            cut, 29.97), (t, cut)
    ft.add_finish(ctx, "film", 2.0, 3.0)                 # not near a cut
    f = ctx.writes[-1][0]["fx"][-1]
    assert (f["start"], f["end"]) == (2.0, 3.0)


def test_cut_snapping_holds_on_the_final_rate_and_the_preview_rate():
    """A 59.94 fps source renders finals at 59.94 and previews at 30. The
    snapped edge must land on the cut frame of the final always, and of the
    preview whenever one centisecond can serve both (rounding the frame
    time UP to the centisecond overshot by up to 0.6 frame at 59.94)."""
    import random
    import fxprims
    import renderer
    rnd = random.Random(5)
    for fps in (23.976, 25.0, 29.97, 50.0, 59.94, 60.0):
        rates = ft._render_rates(fps)
        for _ in range(300):
            cut = round(rnd.uniform(0.5, 60.0), 2)
            t = ft._cut_time(cut, rates)
            assert fxprims.frame_at(t, rates[0]) == \
                renderer.first_frame_at(cut, rates[0]), (fps, cut, t)
            if len(rates) == 2:
                both = [c / 100 for c in range(int(cut * 100) - 4,
                                               int(cut * 100) + 8)
                        if all(fxprims.frame_at(c / 100, f)
                               == renderer.first_frame_at(cut, f)
                               for f in rates)]
                if both:
                    assert fxprims.frame_at(t, rates[1]) == \
                        renderer.first_frame_at(cut, rates[1]), (fps, cut)
    # the case that was a frame late: 7.99 s at 59.94 starts on frame 479
    assert fxprims.frame_at(ft._cut_time(7.99, (59.94, 30.0)), 59.94) == 479


@needs_ffmpeg
def test_match_grade_reads_an_inserts_own_frames_2097(tmp_path, uploads,
                                                       monkeypatch):
    """#2097 (p6562): the matched section is a spliced insert. _frames read
    only the main proxy (out_to_src is None inside an insert), so every call
    answered "could not read frames to match". It now reads the insert's own
    frames and the match lands on the insert's program window."""
    proxy = str(tmp_path / "proxy.mp4")
    clip = str(tmp_path / "clip.png")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=0x707070:s=160x90:r=25:d=30", "-pix_fmt",
                    "yuv420p", proxy], check=True)
    warm = np.zeros((90, 160, 3), np.uint8)
    warm[:] = (200, 160, 90)
    from PIL import Image
    Image.fromarray(warm).save(clip)
    edl = _base()
    edl["inserts"] = [{"id": "in1", "asset_key": "media/7/warm.png",
                       "kind": "image", "at_output_s": 10.0,
                       "duration_s": 2.0}]
    edl = schemas.validate_edl(edl, DUR).model_dump()
    ctx = Ctx(tmp_path, edl=edl, proxy=proxy)
    asset = {"id": 9, "kind": "image_ref", "storage_key": "media/7/warm.png"}
    monkeypatch.setattr(agent_tools, "_resolve_media_asset",
                        lambda c, k, kinds: (asset, None))
    monkeypatch.setattr(agent_tools, "_asset_frames",
                        lambda c, a, times, **k: ([(0, clip)], None))
    got = ft._frames(ctx, ctx.latest_edl()["json"], [10.5, 11.5, 3.0])
    assert len(got) == 3
    assert tuple(got[0][0, 0]) == (200, 160, 90)     # the insert's own pixels
    out = ft.match_grade(ctx, hero_t=3.0, start=10.0, end=12.0)
    assert out.startswith("EDL"), out
    before, after = (float(x) for x in out.split("dE ")[1].rstrip(")")
                     .split(" -> "))
    assert after < before, out


def test_an_insert_close_to_the_frames_shape_fills_it_2097():
    """p6562: a near-same-shape insert kept its own aspect with bars; cover
    keeps >= 85 % of its picture, so auto fit fills the frame. A very
    different shape keeps the whole-picture fit."""
    class C:
        index = {"video": {"width": 1080, "height": 1920}}
    edl = {"frame": {"ratio": "9:16"}}
    close = {"kind": "image_ref", "width": 1000, "height": 1900}
    far = {"kind": "image_ref", "width": 1920, "height": 1080}
    assert agent_tools._cover_keeps_picture(C(), close, edl)
    assert not agent_tools._cover_keeps_picture(C(), far, edl)
    assert not agent_tools._cover_keeps_picture(C(), {"kind": "image_ref"}, edl)
