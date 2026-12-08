"""CC0 music library (list_music_library / add_library_music) and apply_look v2.

The library is a whitelist CATALOGUE of storage objects (worker/music/
manifest.json): an exact slug picks a row, the row's literal legacy-music/
key is copied once into the project, and the copy is placed through
add_music like any project asset. apply_look v2 keeps the classic looks and
adds premium systems that set captions, grade, texture, transition (with
owned sounds) and, on request, a ducked library bed in ONE version.
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_tools  # noqa: E402
import db as dbx  # noqa: E402
import motion_captions  # noqa: E402
import motion_tools  # noqa: E402
import music_library  # noqa: E402
import sound_library  # noqa: E402
import taste  # noqa: E402
from schemas import (CaptionStyle, GradeCustom, STYLIZE_KINDS,  # noqa: E402
                     TRANSITION_STYLES, default_edl, edl_signature,
                     validate_edl)
from timeline import Timeline  # noqa: E402


# ── fakes ───────────────────────────────────────────────────────────────

class _Db:
    def __init__(self):
        self.assets = {}
        self.inserted = []
        self.used = []

    def run(self, fn, *a, **k):
        if fn is dbx.asset_by_key:
            return self.assets.get(a[1])
        if fn is dbx.insert_asset:
            _pid, kind, key = a
            row = {"kind": kind, "storage_key": key,
                   "duration_s": k.get("duration_s"),
                   "meta": k.get("meta") or {}}
            self.assets[key] = row
            self.inserted.append(row)
            return len(self.inserted)
        if fn is dbx.library_music_used_by_user:
            return list(self.used)
        if getattr(fn, "__name__", "") == "<lambda>":
            return []
        return None


class _Storage:
    def __init__(self, missing=()):
        import music_choose
        self.objects = {m["storage_key"] for m in music_library.entries()
                        if m["storage_key"] not in set(missing)}
        # Valmera's own choice comes from the licensed library (music_choose)
        self.objects |= {t["storage_key"] for t in music_choose.tracks()
                         if t["storage_key"] not in set(missing)}
        self.copies = []

    def exists(self, key):
        return key in self.objects

    def copy_object(self, src, dst):
        if src not in self.objects:
            raise RuntimeError("An error occurred (404) when calling the "
                               "HeadObject operation: Not Found")
        self.copies.append((src, dst))
        self.objects.add(dst)


def _words(n=60, step=0.5):
    vocab = ("this changed everything about how we build companies and the "
             "number was 400 million dollars in revenue").split()
    return [{"w": vocab[i % len(vocab)], "t0": round(0.4 + i * step, 3),
             "t1": round(0.4 + i * step + 0.4, 3), "speaker": "S0"}
            for i in range(n)]


class _Ctx:
    project_id = 7
    # The turn's own user message: a library track is placed only when the
    # user picked it (Wave 0 music gate) — tests that place one name it here.
    user_message = ""

    def __init__(self, ratio="9:16", duration=40.0, speech=True, edl=None,
                 shots=None):
        self.duration = duration
        base = edl or default_edl(duration)
        base = json.loads(json.dumps(base))
        base.setdefault("frame", {})
        if ratio:
            base["frame"] = dict(base.get("frame") or {}, ratio=ratio,
                                 mode="crop")
        self._edl = validate_edl(base, duration).model_dump()
        self.writes = []
        self.db = _Db()
        self.job = {"id": 11, "user_id": 3}
        self.has_main_video = True
        words = _words() if speech else []
        self.index = {"video": {"width": 1920, "height": 1080},
                      "words": words,
                      "sentences": ([{"t0": 0.4, "t1": 30.0, "text": "x"}]
                                    if speech else []),
                      "shots": shots or []}

    def latest_edl(self):
        return {"version": len(self.writes) + 1, "json": self._edl}

    def write_edl(self, edl, desc):
        norm = validate_edl(edl, self.duration).model_dump()
        if edl_signature(norm) == edl_signature(self._edl):
            return "NO CHANGE — identical"
        self._edl = norm
        self.writes.append(desc)
        n = len(self.writes)
        return f"EDL v{n} -> v{n + 1}: {desc}"


@pytest.fixture
def store(monkeypatch):
    s = _Storage()
    monkeypatch.setattr(music_library.storage, "exists", s.exists)
    monkeypatch.setattr(music_library.storage, "copy_object", s.copy_object)
    return s


@pytest.fixture
def kit(monkeypatch):
    placed = []

    def fake(ctx, sid):
        placed.append(sid)
        return f"sfx/{ctx.project_id}/lib-{sid}.flac"
    monkeypatch.setattr(motion_tools, "ensure_library_asset", fake)
    return placed


@pytest.fixture(autouse=True)
def _engine_on(monkeypatch):
    # The premium looks write browser captions only where the engine exists;
    # pin it on so these tests do not depend on the host's Playwright.
    monkeypatch.setattr(motion_tools.motion_engine, "authorable", lambda: True)


@pytest.fixture(autouse=True)
def _no_perception(monkeypatch):
    # emphasis picking must not try to load audio perception in unit tests
    monkeypatch.setattr(agent_tools, "_get_perception",
                        lambda ctx: (_ for _ in ()).throw(RuntimeError("off")),
                        raising=False)


# ── the catalogue ───────────────────────────────────────────────────────

def test_manifest_is_a_cc0_whitelist_of_literal_storage_objects():
    rows = music_library.entries()
    assert len(rows) == 24
    assert len(music_library.catalog()) == 23
    for r in rows:
        assert r["license"] == "CC0"
        assert r["storage_key"] == "legacy-music/" + r["file"]
        assert r["source_url"].startswith("https://freemusicarchive.org/")
        assert r["mood"] in music_library.MOODS
        assert isinstance(r["bytes"], int) and len(r["sha256"]) == 64
    assert {r["mood"] for r in music_library.catalog()} == \
        set(music_library.MOODS)


def test_manifest_rows_with_foreign_keys_are_never_loaded():
    good = dict(music_library.entries()[1])
    assert music_library._valid_row(good)
    for bad in ({"storage_key": "music/1/secret.mp3"},
                {"storage_key": "legacy-music/../renders/x.mp3"},
                {"file": "../x.mp3"},
                {"license": "CC BY"},
                {"mood": "techno"},
                {"slug": "Hip Hop!"}):
        assert not music_library._valid_row(dict(good, **bad)), bad


def test_find_is_exact_slug_only():
    t, err = music_library.find("hiphop-abducted")
    assert t and t["title"] == "Abducted" and err is None
    assert music_library.find("library:hiphop-abducted")[0]["slug"] == \
        "hiphop-abducted"                       # stale pre-August reference
    for probe in ("hiphop", "hiphop-abd", "abducted",
                  "legacy-music/hiphop-abducted.mp3",
                  "music/1/library-hiphop-abducted.mp3", "../x", ""):
        t, err = music_library.find(probe)
        assert t is None and err.startswith("REJECTED"), probe
    t, err = music_library.find("upbeat-50-over-the-speed-limit")
    assert t is None and "retired" in err


def test_body_start_skips_quiet_intros_only_where_measured():
    rows = music_library.catalog()
    with_intro = [r for r in rows if music_library.body_start(r) > 0]
    assert len(with_intro) == 12
    for r in rows:
        b = r["body_s"]
        assert isinstance(b, float) and 0.0 <= b < r["duration_s"] - 10, r
        assert music_library.body_start(r) == b
    t = music_library.find("chill-calm-currents-lofi-relax-calm")[0]
    assert music_library.body_start(t) == 11.9   # -27 LUFS for 12s
    for bad in ({}, {"body_s": "x"}, {"body_s": -3},
                {"body_s": 175.0, "duration_s": 180.0}):
        assert music_library.body_start(bad) == 0.0


def test_library_beds_start_on_the_body_unless_told_otherwise(store):
    ctx = _Ctx()
    ctx.user_message = "use Back In The 80s"
    out = music_library.add_library_music(ctx, "upbeat-back-in-the-80s")
    assert out.startswith("EDL v1"), out
    assert ctx.latest_edl()["json"]["music"][0]["offset_s"] == 7.98
    assert "Starts 7.98s into the track" in out
    out = music_library.add_library_music(ctx, "upbeat-back-in-the-80s",
                                          offset_s=0)
    assert not ctx.latest_edl()["json"]["music"][1]["offset_s"]
    assert "Starts" not in out
    spec = music_library.TOOL_SPECS["add_library_music"][2]
    assert "body" in spec["offset_s"]["description"]


def test_list_music_library_groups_by_mood_and_marks_repeats():
    ctx = _Ctx()
    ctx.db.used = ["hiphop-abducted"]
    out = music_library.list_music_library(ctx)
    assert "hiphop-abducted" in out and "add_library_music" in out
    assert "upbeat-50-over-the-speed-limit" not in out
    line = next(ln for ln in out.splitlines() if "hiphop-abducted" in ln)
    assert "already used" in line
    only = music_library.list_music_library(ctx, mood="chill")
    assert "chill-bubbles-lofi-bright-relaxed" in only
    assert "hiphop-abducted" not in only
    assert music_library.list_music_library(ctx, mood="techno") \
        .startswith("REJECTED")


def test_pick_is_deterministic_rotates_by_project_and_avoids_repeats():
    a = music_library.pick(("chill",), "7:editorial")
    assert a == music_library.pick(("chill",), "7:editorial")
    assert a["mood"] == "chill"
    seen = {music_library.pick(("chill",), f"{p}:editorial")["slug"]
            for p in range(40)}
    assert len(seen) == 3                       # every chill bed gets used
    fresh = music_library.pick(("chill", "ambient"), "7:x",
                               avoid={t["slug"] for t in
                                      music_library.browse("chill")})
    assert fresh["mood"] == "ambient"           # spills to the next mood
    everything = {t["slug"] for t in music_library.catalog()}
    assert music_library.pick(("chill",), "7:x", avoid=everything)["mood"] \
        == "chill"                              # all used: still a bed


# ── add_library_music ───────────────────────────────────────────────────

def test_add_library_music_copies_once_registers_licence_and_places(store):
    ctx = _Ctx()
    ctx.user_message = "go with Canon Event"
    out = music_library.add_library_music(ctx, "chill-canon-event-lofi-sad-reflection")
    assert out.startswith("EDL v1"), out
    assert store.copies == [("legacy-music/chill-canon-event-lofi-sad-reflection.mp3",
                             "music/7/library-chill-canon-event-lofi-sad-reflection.mp3")]
    asset = ctx.db.inserted[0]
    assert asset["kind"] == "music"
    meta = asset["meta"]
    assert meta["license"] == "CC0" and meta["author"] == "HoliznaCC0"
    assert meta["library_slug"] == "chill-canon-event-lofi-sad-reflection"
    assert meta["source_url"].startswith("https://freemusicarchive.org/")
    item = ctx.latest_edl()["json"]["music"][0]
    assert item["storage_key"] == "music/7/library-chill-canon-event-lofi-sad-reflection.mp3"
    assert item["gain_db"] == -18.0 and item["duck"] is True
    assert item["duck_mode"] == "smooth" and item["loop"] is True
    assert "Valmera CC0 library" in item["purpose"]
    assert "CC0" in out and "no attribution" in out
    # A second placement reuses the project copy — no second copy/insert.
    out2 = music_library.add_library_music(
        ctx, "chill-canon-event-lofi-sad-reflection", start=0, end=10,
        gain_db=-21)
    assert out2.startswith("EDL v2"), out2
    assert len(store.copies) == 1 and len(ctx.db.inserted) == 1
    assert ctx.latest_edl()["json"]["music"][1]["gain_db"] == -21.0


def test_missing_storage_object_is_an_honest_no_op(monkeypatch):
    s = _Storage(missing=("legacy-music/hiphop-abducted.mp3",))
    monkeypatch.setattr(music_library.storage, "exists", s.exists)
    monkeypatch.setattr(music_library.storage, "copy_object", s.copy_object)
    ctx = _Ctx()
    ctx.user_message = "the track Abducted please"
    out = music_library.add_library_music(ctx, "hiphop-abducted")
    assert out.startswith("UNAVAILABLE") and "Do NOT claim" in out
    assert ctx.writes == [] and ctx.db.inserted == []


def test_unknown_or_retired_slug_never_touches_storage(store):
    ctx = _Ctx()
    for slug in ("hiphop", "upbeat-50-over-the-speed-limit"):
        assert music_library.add_library_music(ctx, slug).startswith("REJECTED")
    assert store.copies == [] and ctx.writes == []


def test_library_tools_are_registered_and_routed():
    for name in ("list_music_library", "add_library_music"):
        assert name in agent_tools.TOOLS
        assert name in agent_tools.TOOL_DOMAINS["audio"]
        assert name in agent_tools.REQUIRED_ARGS
        assert not agent_tools._tool_disabled(name)
    assert agent_tools.REQUIRED_ARGS["add_library_music"] == ["slug"]
    assert "add_library_music" in agent_tools.WRITE_TOOLS
    assert "list_music_library" not in agent_tools.WRITE_TOOLS
    names = {row["function"]["name"] for row in agent_tools.openai_tools()}
    assert {"list_music_library", "add_library_music"} <= names


# ── apply_look: data integrity ──────────────────────────────────────────

def test_every_look_component_is_a_real_renderable_value():
    presets = set(agent_tools.CAPTION_PRESETS)
    gc_fields = set(GradeCustom.model_fields)
    for name, look in agent_tools.LOOKS.items():
        assert "sound_design" not in look, name     # implemented, not dead
        caps = look.get("captions") or {}
        assert caps.get("preset") in presets, name
        if caps.get("motion_look"):
            assert caps["motion_look"] in motion_captions.LOOKS, name
        CaptionStyle(**{k: v for k, v in caps.items() if v is not None})
        assert look.get("grade") in (None, "vibrant", "warm", "cool", "bw",
                                     "vintage", "cinematic"), name
        assert set(look.get("grade_custom") or {}) <= gc_fields, name
        GradeCustom(**(look.get("grade_custom") or {}))
        st = look.get("stylize") or ()
        st = (st,) if st and isinstance(st[0], str) else st
        assert all(k in STYLIZE_KINDS and 0 < i <= 1 for k, i in st), name
        if look.get("transition"):
            assert look["transition"][0] in TRANSITION_STYLES, name
        kinds, _gain = look.get("transition_sfx") or ((), 0)
        assert all(k in sound_library.ROLE_ALIASES for k in kinds), name
        assert all(sound_library.pick(k) for k in kinds), name   # approved recordings exist
        assert all(m in music_library.MOODS for m in look.get("music", ())), name
        if look.get("system"):
            assert caps.get("motion_look"), name
            assert -21.0 <= look["music_db"] <= -15.0, name
            assert look["fade_in_s"] == 0.0, name
    assert {"editorial", "creator_punch", "cinematic_doc", "mono_noir",
            "clean_minimal"} <= {n for n, lk in agent_tools.LOOKS.items()
                                 if lk.get("system")}
    schema = agent_tools.TOOLS["apply_look"][2]
    assert set(schema["name"]["enum"]) == set(agent_tools.LOOKS)
    assert "music" in schema


# ── apply_look: classic looks stay compatible ───────────────────────────

def test_classic_hype_on_landscape_is_unchanged_plus_real_sound_design(kit):
    ctx = _Ctx(ratio="16:9")
    out = agent_tools.apply_look(ctx, "hype", transition_sounds=True)
    assert out.startswith("EDL v1"), out
    edl = ctx.latest_edl()["json"]
    st = edl["captions"]["style"]
    assert st["preset"] == "beast" and st["size"] == "xl"
    assert st.get("motion_look") is None
    fx = edl["effects"]
    assert fx["grade"] == "vibrant"
    assert fx["transition"]["style"] == "zoom_punch"
    assert fx["transition"]["duration_s"] == 0.25
    assert fx["fade_out_s"] == 0.6                 # landscape keeps its fade
    assert not edl.get("music")                    # no music unless asked
    # one continuous take: nothing to transition, so no sounds, said so
    assert not edl.get("sfx") and kit == []
    assert "fires only where the footage really changes" in out


def test_classic_looks_never_fade_a_vertical_short_from_black():
    for name in ("cinematic", "luxury", "clean"):
        ctx = _Ctx(ratio="9:16")
        out = agent_tools.apply_look(ctx, name)
        assert out.startswith("EDL v1"), (name, out)
        fx = ctx.latest_edl()["json"]["effects"] or {}
        assert not fx.get("fade_in_s"), name
        assert not fx.get("fade_out_s"), name
        assert "no fade in from black" in out, name
    ctx = _Ctx(ratio="16:9")
    agent_tools.apply_look(ctx, "cinematic")
    fx = ctx.latest_edl()["json"]["effects"]
    assert fx["fade_in_s"] == 1.0 and fx["fade_out_s"] == 1.0


# ── apply_look: premium systems ─────────────────────────────────────────

def test_editorial_sets_a_coherent_system_in_one_version(monkeypatch):
    monkeypatch.setattr(motion_tools.motion_engine, "authorable", lambda: True)
    ctx = _Ctx(ratio="9:16")
    seeded = json.loads(json.dumps(ctx._edl))
    seeded["effects"] = {"fade_in_s": 1.0,
                         "grade_custom": {"exposure": 0.3, "tint": 0.4}}
    seeded["captions"] = {"mode": "from_transcript", "max_words_per_caption": 8,
                          "style": {"preset": "stacked", "font": "Anton",
                                    "size_scale": 1.6}}
    ctx._edl = validate_edl(seeded, ctx.duration).model_dump()
    out = agent_tools.apply_look(ctx, "editorial")
    assert out.startswith("EDL v1") and len(ctx.writes) == 1, out
    edl = ctx.latest_edl()["json"]
    caps = edl["captions"]
    st = caps["style"]
    assert st["motion_look"] == "serif" and st["preset"] == "editorial"
    assert st["color"] == "#F5F1EA" and st["highlight_color"] == "#F2C94C"
    assert st.get("font") is None and st.get("size_scale") is None
    assert caps.get("max_words_per_caption") is None
    assert caps["emphasis_words"]                  # accent words chosen
    assert motion_captions.look_of(edl) == "serif"
    fx = edl["effects"]
    assert fx["grade"] is None
    gc = {k: v for k, v in fx["grade_custom"].items() if v is not None}
    assert gc == agent_tools.LOOKS["editorial"]["grade_custom"]  # replaced
    kinds = sorted((s["kind"], s["intensity"]) for s in fx["stylize"])
    assert kinds == [("grain", 0.18), ("vignette", 0.25)]
    assert fx["transition"]["style"] == "dip_white"
    # a talking vertical short: the base keeps to media joins, never a dip
    # at a camera change inside the conversation (test_jre2_run_fixes)
    assert fx["transition"]["scope"] == "media"
    assert not fx.get("fade_in_s")                 # vertical: opens on picture
    assert "fade in cleared" in out
    assert "HERO MOMENTS" in out and "hook_title" in out
    assert '"treatment": "serif"' in out and '"accent": "#F2C94C"' in out
    # No music was asked: the look names the route (Valmera may choose the
    # bed when the user asks for music), never a question.
    assert "music='auto'" in out and "ask_user" not in out
    assert not edl.get("music")


def test_switching_systems_replaces_texture_grade_and_owned_sounds(kit):
    ctx = _Ctx(ratio="9:16", duration=40.0,
               edl=_broll_edl(40.0, [10.0, 22.0]))
    out = agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    assert out.startswith("EDL v1"), out
    edl = ctx.latest_edl()["json"]
    tx = [s for s in edl["sfx"] if s["id"].startswith("look_tx")]
    # 2 inserts -> 4 junctions (in/out of each B-roll), all transitioned,
    # but only each B-roll's ENTRY is sounded — accents, not a sound per cut
    assert edl["effects"]["transition"].get("junctions") is None
    assert len(tx) == 2
    assert {sound_library.get(s["storage_key"].split("lib-")[1][:-5])["role"]
            for s in tx} <= {"whoosh", "swish"}
    # the whoosh PEAKS on the cut: placed before the junction, not on it
    entry_times = [10.0, 24.0]                    # inserts shift later cuts
    for s, t in zip(sorted(tx, key=lambda s: s["at"]), entry_times):
        assert t - 0.4 < s["at"] < t, (s, t)
        assert "into ins" in s["purpose"]
    assert "2 of 4 scene transition(s) left unsounded" in out
    user_sound = {"id": "sx1", "storage_key": "sfx/7/kit-pop_soft.wav",
                  "at": 5.0, "gain_db": -8.0, "purpose": "user pop"}
    edl2 = json.loads(json.dumps(edl))
    edl2["sfx"].append(user_sound)
    ctx._edl = validate_edl(edl2, ctx.duration).model_dump()
    out = agent_tools.apply_look(ctx, "mono_noir", transition_sounds=True)
    assert out.startswith("EDL v2"), out
    edl = ctx.latest_edl()["json"]
    fx = edl["effects"]
    # owner taste (15 Oct): noir pushes the colour down; black and white is
    # a device on its moment, never the whole short's grade
    assert fx["grade"] is None
    gc = {k: v for k, v in fx["grade_custom"].items() if v is not None}
    assert gc == agent_tools.LOOKS["mono_noir"]["grade_custom"]
    assert 0.4 <= gc["saturation"] < 1.0
    assert "BLACK AND WHITE is this look's device" in out
    assert sorted(s["kind"] for s in fx["stylize"]) == ["grain", "vignette"]
    assert [s["intensity"] for s in fx["stylize"] if s["kind"] == "grain"] \
        == [0.32]
    assert edl["captions"]["style"]["motion_look"] == "stack"
    assert edl["captions"]["style"]["highlight_color"] == "#ED080D"
    tx = [s for s in edl["sfx"] if s["id"].startswith("look_tx")]
    assert len(tx) == 2 and any("glitch" in s["storage_key"] for s in tx)
    assert any(s["id"] == "sx1" for s in edl["sfx"])   # user sound kept
    # clean_minimal = hard cuts: transition AND its sounds go
    out = agent_tools.apply_look(ctx, "clean_minimal")
    edl = ctx.latest_edl()["json"]
    assert edl["effects"].get("transition") is None
    assert [s["id"] for s in edl["sfx"]] == ["sx1"]
    assert not edl["effects"].get("stylize")
    assert "transitions cleared" in out


def test_dense_scene_changes_get_a_time_spaced_subset(kit):
    cuts = [4.0, 8.0, 12.0, 16.0, 20.0, 24.0, 28.0, 32.0]
    ctx = _Ctx(ratio="9:16", duration=40.0, edl=_broll_edl(40.0, cuts, 1.0))
    out = agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    assert out.startswith("EDL v1"), out
    edl = ctx.latest_edl()["json"]
    tr = edl["effects"]["transition"]
    assert tr["junctions"] and len(tr["junctions"]) <= 48 // 5
    times = _junction_times(ctx, edl)
    assert len(times) == len(tr["junctions"])
    assert all(b - a >= 5.0 - 1e-6 for a, b in zip(times, times[1:]))
    tx = sorted(s["at"] for s in edl["sfx"] if s["id"].startswith("look_tx"))
    # 48s -> taste allows 6 sounds; 2 stay free for the hero graphics
    assert 1 <= len(tx) <= 6 - agent_tools.LOOK_SFX_HERO_RESERVE
    assert all(b - a >= 5.0 - 0.5 for a, b in zip(tx, tx[1:]))
    assert "at least 5s apart" in out and "left unsounded" in out
    assert not _sound_or_cadence_findings(ctx, edl)


def test_a_picked_library_track_lays_a_ducked_bed_in_the_same_version(store):
    # Owner, 13 Nov 2026: the look may choose its bed ('auto' takes a track
    # in the look's moods, stamped as Valmera's choice); the user's pick is
    # placed as theirs.
    auto = _Ctx(ratio="9:16")
    out = agent_tools.apply_look(auto, "editorial", music="auto")
    assert out.startswith("EDL v1") and len(auto.writes) == 1, out
    assert auto.latest_edl()["json"]["music"][0]["provenance"] == "valmera_chosen"
    ctx = _Ctx(ratio="9:16")
    ctx.user_message = "the Calm Currents one"
    slug = "chill-calm-currents-lofi-relax-calm"
    out = agent_tools.apply_look(ctx, "editorial", music=slug)
    assert out.startswith("EDL v1") and len(ctx.writes) == 1, out
    edl = ctx.latest_edl()["json"]
    m = edl["music"][0]
    assert m["storage_key"] == f"music/7/library-{slug}.mp3"
    assert m["provenance"] == "user_picked_library"
    assert m["gain_db"] == -18.0 and m["duck"] and m["duck_mode"] == "smooth"
    track = music_library.find(slug)[0]
    assert m["offset_s"] == (music_library.body_start(track) or None)
    assert "'editorial' look" in m["purpose"]
    assert "CC0" in out
    # a second application never stacks a second bed
    out = agent_tools.apply_look(ctx, "creator_punch", music=slug)
    assert len(ctx.latest_edl()["json"]["music"]) == 1
    assert "music left as is" in out


def test_music_choice_by_picked_slug_and_lead_without_speech(store):
    ctx = _Ctx(ratio="9:16", speech=False)
    # Wave 4 (cause 3): music leads only over a measured silent programme;
    # no transcribed speech alone no longer makes it the lead.
    ctx._music_levels = {"source": -70.0}
    # Wave 2: a whole-short B&W look needs the user's ask for black and white
    ctx.user_message = "Dance Of The Dead, black and white"
    out = agent_tools.apply_look(ctx, "mono_noir", music="hiphop-dance-of-the-dead")
    assert out.startswith("EDL v1"), out
    m = ctx.latest_edl()["json"]["music"][0]
    assert m["storage_key"] == "music/7/library-hiphop-dance-of-the-dead.mp3"
    assert m["gain_db"] == -4.0                    # no speech: music leads
    ctx = _Ctx(ratio="9:16")
    out = agent_tools.apply_look(ctx, "clean_minimal", music="cinematic")
    assert out.startswith("EDL v1"), out                     # a mood picks a bed
    m = ctx.latest_edl()["json"]["music"][0]
    assert m["provenance"] == "valmera_chosen"
    # chosen against the references from the licensed library, never by hash
    import music_choose
    import music_gate
    cid = music_gate.library_slug(m["storage_key"])
    assert cid in {t["cid"] for t in music_choose.choosable()}
    assert "chosen by Valmera against the references" in out
    ctx = _Ctx(ratio="9:16")
    ctx.user_message = "use After midnight"
    agent_tools.apply_look(ctx, "clean_minimal",
                           music="cinematic-after-midnight")
    m = ctx.latest_edl()["json"]["music"][0]
    assert "library-cinematic-" in m["storage_key"] and m["gain_db"] == -20.0


def test_bad_music_choice_is_rejected_before_anything_changes(store):
    ctx = _Ctx()
    out = agent_tools.apply_look(ctx, "editorial", music="techno")
    assert out.startswith("REJECTED") and "exact" in out
    assert ctx.writes == [] and store.copies == []
    out = agent_tools.apply_look(ctx, "editorial", music="none")
    assert out.startswith("EDL v1") and not ctx.latest_edl()["json"]["music"]


def test_missing_library_object_still_applies_the_look(monkeypatch):
    s = _Storage(missing=[r["storage_key"] for r in music_library.entries()])
    monkeypatch.setattr(music_library.storage, "exists", s.exists)
    monkeypatch.setattr(music_library.storage, "copy_object", s.copy_object)
    ctx = _Ctx()
    ctx.user_message = "Across the border"
    out = agent_tools.apply_look(ctx, "cinematic_doc",
                                 music="cinematic-across-the-border")
    assert out.startswith("EDL v1"), out
    assert not ctx.latest_edl()["json"]["music"]
    assert "music NOT added" in out and "UNAVAILABLE" in out


def _broll_edl(duration, cuts, ins_dur=2.0):
    """Keep split at each cut with a still insert spliced in there."""
    points = [0.0] + list(cuts) + [duration]
    keep = [[points[i], points[i + 1]] for i in range(len(points) - 1)]
    edl = default_edl(duration)
    edl["keep"] = keep
    edl["inserts"] = [{"id": f"ins{i + 1}", "asset_key": f"img/7/{i}.png",
                       "kind": "image", "at_output_s": c, "duration_s": ins_dur}
                      for i, c in enumerate(cuts)]
    return edl


def _junction_times(ctx, edl):
    return [r["t"] for r in agent_tools._look_junction_rows(ctx, edl)]


def _sound_or_cadence_findings(ctx, edl):
    """taste.critique findings a one-call look must never cause by itself
    (finishing_review turns them into repair directives)."""
    tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
    found = taste.critique(edl, ctx.index, tl, src_w=1920, src_h=1080,
                           user_asked="make it look premium")
    return [f for f in found
            if "sound effects in" in f or "transitions across" in f
            or "attention-grabbing devices" in f]


def _talking_ctx(duration, cuts, ins_dur):
    # one continuous take: only the B-roll junctions are scene changes
    ctx = _Ctx(ratio="9:16", duration=duration,
               edl=_broll_edl(duration, cuts, ins_dur),
               shots=[{"id": 0, "start": 0.0, "end": duration}])
    ctx.index["words"] = _words(n=int((duration - 1) / 0.5), step=0.5)
    ctx.index["sentences"] = [{"t0": 0.4, "t1": duration - 1, "text": "x"}]
    return ctx


# ── apply_look: transition sounds are budgeted accents ──────────────────

@pytest.mark.parametrize("name", ["creator_punch", "editorial", "mono_noir",
                                  "cinematic_doc", "hype"])
def test_four_brolls_in_36s_stay_inside_the_sound_budget(kit, name):
    # 30s talk + four 1.5s B-rolls = 36s with 8 junctions in in/out pairs
    # 1.5s apart. Before: 7 look sounds, "7 sound effects in 36s".
    ctx = _talking_ctx(30.0, [5.0, 10.0, 15.0, 20.0], 1.5)
    out = agent_tools.apply_look(ctx, name, transition_sounds=True)
    assert out.startswith("EDL v1"), out
    edl = ctx.latest_edl()["json"]
    assert not _sound_or_cadence_findings(ctx, edl)
    tx = sorted((s for s in edl["sfx"] if s["id"].startswith("look_tx")),
                key=lambda s: s["at"])
    assert 1 <= len(tx) <= taste.SFX_PER_S and len(tx) <= 2
    entries = {5.0, 11.5, 18.0, 24.5}             # B-roll entry cuts
    for s in tx:
        land = s["at"] + sound_library.peak_s(
            s["storage_key"].split("lib-")[1][:-5])
        assert any(abs(land - t) < 0.01 for t in entries), s
    # the visual subset is time-spaced too: never an in/out pair 1.5s apart
    times = _junction_times(ctx, edl)
    assert all(b - a >= 5.0 - 1e-6 for a, b in zip(times, times[1:]))
    assert "left unsounded" in out


def test_two_brolls_plus_the_recommended_hero_stay_inside_the_budget(kit,
                                                                    monkeypatch):
    monkeypatch.setattr(motion_tools, "_probe_item", lambda *a, **k: None)
    ctx = _talking_ctx(30.0, [8.0, 18.0], 2.0)    # 34s program
    out = agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    assert out.startswith("EDL v1"), out
    assert "HERO MOMENTS" in out and "hook_title" in out
    assert "Ceiling for this 34s cut: 4 sound effects (2 placed)" in out
    assert "a maximum, not a target" in out
    res = motion_tools.add_motion_graphic(
        ctx, "hook_title", 0.3, params={"text": "This changed *everything*"}, sfx=True)
    assert res.startswith("EDL v2"), res
    edl = ctx.latest_edl()["json"]
    assert any(s["id"].startswith("mg_") for s in edl["sfx"])
    assert not _sound_or_cadence_findings(ctx, edl)


def test_long_programs_get_more_sounds_but_never_past_the_budget(kit):
    ctx = _talking_ctx(60.0, [10.0, 20.0, 30.0, 40.0, 50.0], 2.0)  # 70s
    out = agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    edl = ctx.latest_edl()["json"]
    tx = [s for s in edl["sfx"] if s["id"].startswith("look_tx")]
    budget = int(70 / taste.SFX_PER_S)
    assert len(tx) <= budget - agent_tools.LOOK_SFX_HERO_RESERVE
    assert len(tx) == 5                           # one per B-roll entry
    assert not _sound_or_cadence_findings(ctx, edl)
    assert "5 of 10 scene transition(s) left unsounded" in out


def test_look_sounds_respect_existing_sounds_and_their_budget(kit):
    ctx = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    seeded = json.loads(json.dumps(ctx._edl))
    seeded["sfx"] = [{"id": "sx1", "storage_key": "sfx/7/kit-pop_soft.wav",
                      "at": 7.6, "gain_db": -8.0, "purpose": "user hit"}]
    ctx._edl = validate_edl(seeded, ctx.duration).model_dump()
    agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    edl = ctx.latest_edl()["json"]
    tx = [s for s in edl["sfx"] if s["id"].startswith("look_tx")]
    # the user's sound already marks the first entry: only the second rings
    assert len(tx) == 1 and 19.5 < tx[0]["at"] < 20.0
    # a sound-heavy edit gets no look sounds at all
    seeded["sfx"] = [{"id": f"sx{i}", "storage_key": "sfx/7/kit-pop_soft.wav",
                      "at": 1.0 + 6 * i, "gain_db": -8.0} for i in range(3)]
    ctx = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    ctx._edl = validate_edl(seeded, ctx.duration).model_dump()
    out = agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    edl = ctx.latest_edl()["json"]
    assert not [s for s in edl["sfx"] if s["id"].startswith("look_tx")]
    assert "4 of 4 scene transition(s) left unsounded" in out


def test_insert_edits_drop_look_sounds_whose_transition_moved(kit):
    ctx = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    before = [s for s in ctx.latest_edl()["json"]["sfx"]
              if s["id"].startswith("look_tx")]
    assert len(before) == 2
    out = agent_tools.remove_insert(ctx, "ins1")
    assert out.startswith("EDL v2"), out
    edl = ctx.latest_edl()["json"]
    tx = [s for s in edl["sfx"] if s["id"].startswith("look_tx")]
    # ins1's whoosh would now play over a plain cut: it goes, said so
    assert [s["id"] for s in tx] == ["look_tx2"]
    assert "look_tx1" in out and "Re-apply the look" in out
    # the surviving one still leads into a firing transition
    t = _junction_times(ctx, edl)
    assert any(0 <= x - tx[0]["at"] <= agent_tools.LOOK_SFX_LEAD_MAX_S
               for x in t)
    # user sounds are never pruned, and with no look sounds nothing changes
    ctx2 = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    seeded = json.loads(json.dumps(ctx2._edl))
    seeded["sfx"] = [{"id": "sx1", "storage_key": "sfx/7/kit-pop_soft.wav",
                      "at": 7.8, "gain_db": -8.0}]
    ctx2._edl = validate_edl(seeded, ctx2.duration).model_dump()
    out = agent_tools.remove_insert(ctx2, "ins1")
    assert [s["id"] for s in ctx2.latest_edl()["json"]["sfx"]] == ["sx1"]
    assert "Re-apply the look" not in out


def test_without_the_browser_engine_captions_fall_back_to_the_preset(
        monkeypatch):
    monkeypatch.setattr(motion_tools.motion_engine, "authorable", lambda: False)
    ctx = _Ctx(ratio="9:16")
    out = agent_tools.apply_look(ctx, "editorial")
    assert out.startswith("EDL v1"), out
    st = ctx.latest_edl()["json"]["captions"]["style"]
    assert st.get("motion_look") is None          # libass burn still runs
    assert st["preset"] == "editorial"
    assert st["color"] == "#F5F1EA" and st["highlight_color"] == "#F2C94C"
    assert "motion captions are not available" in out
    assert "captions preset 'editorial'" in out


def test_a_classic_look_after_a_system_clears_its_motion_captions():
    ctx = _Ctx(ratio="9:16")
    agent_tools.apply_look(ctx, "mono_noir")
    assert motion_captions.look_of(ctx.latest_edl()["json"]) == "stack"
    agent_tools.apply_look(ctx, "hype")
    edl = ctx.latest_edl()["json"]
    assert motion_captions.look_of(edl) is None
    assert edl["captions"]["style"]["preset"] == "beast"


def test_library_music_without_speech_leads_undiminished(store):
    ctx = _Ctx(speech=False)
    # Wave 4 (cause 3): a lead needs a measured silent programme under it.
    ctx._music_levels = {"source": -70.0}
    ctx.user_message = "hiphop-abducted"
    out = music_library.add_library_music(ctx, "hiphop-abducted")
    assert out.startswith("EDL v1"), out
    m = ctx.latest_edl()["json"]["music"][0]
    assert m["gain_db"] == -4.0 and m["duck"] is False
    spec = music_library.TOOL_SPECS["add_library_music"][2]
    assert "duck" in spec and "Omit" in spec["duck"]["description"]


def test_used_by_user_counts_only_music_the_latest_edl_plays():
    seen = {}

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            seen["sql"], seen["params"] = sql, params

        def fetchall(self):
            return [{"slug": "hiphop-abducted"}]

    class _Conn:
        def cursor(self):
            return _Cur()

    assert dbx.library_music_used_by_user(_Conn(), 3, 7) == ["hiphop-abducted"]
    sql = " ".join(seen["sql"].split())
    assert "FROM edls e WHERE e.project_id = a.project_id" in sql
    assert "ORDER BY e.version DESC LIMIT 1" in sql
    assert ("le.json->'music' @> jsonb_build_array( "
            "jsonb_build_object('storage_key', a.storage_key))") in sql
    assert seen["params"] == (3, 7, 7, 24)


def test_music_fallback_hint_offers_the_library_only_when_it_ships(
        monkeypatch):
    import agent_loop
    hint = agent_loop._nearest_alternative("add some background music")
    assert "list_music_library" in hint and "genre/vibe" not in hint.lower()
    monkeypatch.setattr(music_library, "available", lambda: False)
    hint = agent_loop._nearest_alternative("add some background music")
    assert "list_music_library" not in hint and "CC0" not in hint


def test_look_sounds_peak_once_on_their_junction(monkeypatch):
    # apply_look already pre-rolled by peak_s: the shared placement keeps
    # exactly that (no second shift, no skip, no cap on a whoosh/swish)
    monkeypatch.setattr(motion_tools, "ensure_library_asset",
                        lambda ctx, sid: sound_library.asset_key(ctx.project_id, sid))
    ctx = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    out = agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    assert out.startswith("EDL v1"), out
    edl = ctx.latest_edl()["json"]
    tx = [s for s in edl["sfx"] if s["id"].startswith("look_tx")]
    assert len(tx) == 2
    entries = [8.0, 20.0]                         # each B-roll's entry cut
    for s, t in zip(sorted(tx, key=lambda s: s["at"]), entries):
        sid = sound_library.id_for_key(s["storage_key"])
        assert s["at"] == round(t - sound_library.peak_s(sid), 2), s
        assert not s.get("offset_s") and not s.get("dur_s"), s
        assert abs(sound_library.hit_at(s) - t) <= 0.006, s


# ── apply_look: no sound unless asked (owner, Oct 10 2026) ──────────────
# Zooms and sound effects are optional, never rules: a look places NO sound
# unless the caller passes transition_sounds=true (the ability is kept and
# budgeted above), and no look ever writes a zoom.

@pytest.mark.parametrize("name", sorted(agent_tools.LOOKS))
def test_no_look_places_a_sound_or_a_zoom_by_default(kit, name):
    ctx = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    out = agent_tools.apply_look(ctx, name)
    assert out.startswith("EDL v1"), out
    edl = ctx.latest_edl()["json"]
    assert not edl.get("sfx") and kit == [], (name, edl.get("sfx"))
    assert not (edl.get("effects") or {}).get("zooms"), name
    assert "places sounds only when transition_sounds=true" in out
    if agent_tools.LOOKS[name].get("transition_sfx") \
            and (edl.get("effects") or {}).get("transition"):
        assert "no transition sounds placed" in out, name
    if agent_tools.LOOKS[name].get("system"):
        # the hero-moment receipt offers sound as an option, never a budget
        # to spend
        assert "Sound effects are optional, never rules" in out, name
        assert "a maximum, not a target" in out, name
        assert "brings its own cues" not in out, name


def test_reapplying_keeps_requested_look_sounds_only_where_they_still_fire(kit):
    ctx = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    agent_tools.apply_look(ctx, "creator_punch", transition_sounds=True)
    asked = [s["id"] for s in ctx.latest_edl()["json"]["sfx"]]
    assert asked == ["look_tx1", "look_tx2"]
    # a later default call (another refinement) neither adds nor strips the
    # sounds the user asked for while their transitions still fire ...
    agent_tools.apply_look(ctx, "editorial")
    assert [s["id"] for s in ctx.latest_edl()["json"]["sfx"]] == asked
    # ... false removes them, and a look with hard cuts drops them too
    out = agent_tools.apply_look(ctx, "editorial", transition_sounds=False)
    assert not ctx.latest_edl()["json"].get("sfx")
    assert "removed 2 earlier look transition sound(s)" in out
    ctx2 = _talking_ctx(30.0, [8.0, 18.0], 2.0)
    agent_tools.apply_look(ctx2, "creator_punch", transition_sounds="true")
    agent_tools.apply_look(ctx2, "clean_minimal")
    assert not ctx2.latest_edl()["json"].get("sfx")


def test_transition_sounds_is_an_explicit_boolean_option():
    schema = agent_tools.TOOLS["apply_look"][2]
    assert schema["transition_sounds"]["type"] == "boolean"
    assert "Omit" in schema["transition_sounds"]["description"]
    desc = agent_tools.TOOLS["apply_look"][1]
    assert "places NO sound unless transition_sounds=true" in desc
    assert "cuts with whooshes" not in desc
