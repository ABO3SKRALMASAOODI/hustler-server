"""#2330 (p6534): 'velocity montage synced to this song' with the user's mp3
uploaded (asset 44630). analyze_music/plan_to_music answered "no music item
the user supplied" for the fetched song (no user provenance) and never read
the upload. Any sounding music item counts; an upload is found by its id or
storage key, and plan_to_music lays an unplaced upload first."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agent_tools                                        # noqa: E402
from tools_ext import montage_tools, rhythm_tools        # noqa: E402

UPLOAD = {"id": 44630, "storage_key": "music/6534/velocity.mp3",
          "duration_s": 180.0, "sha256": "ab", "meta": {}}


class DB:
    def run(self, fn, *a, **k):
        return [dict(UPLOAD)]


class Ctx:
    db = DB()
    project_id = 6534

    def __init__(self, edl):
        self._edl = edl

    def latest_edl(self):
        return {"version": 3, "json": self._edl}


def test_a_fetched_song_without_user_provenance_is_the_music():
    edl = {"music": [{"id": "mus1", "storage_key": "fetched/6534/x.mp3"}]}
    assert [m["id"] for m in rhythm_tools._user_music(edl)] == ["mus1"]
    items, note = rhythm_tools.find_music(Ctx(edl), edl, "mus1")
    assert items[0]["id"] == "mus1" and not note


def test_user_upload_sorts_before_a_fetched_track():
    edl = {"music": [{"id": "mus1", "storage_key": "a"},
                     {"id": "mus2", "storage_key": "b", "provenance": "user_upload"},
                     {"id": "mus3", "storage_key": "c", "mute": True}]}
    assert [m["id"] for m in rhythm_tools._user_music(edl)] == ["mus2", "mus1"]


def test_an_uploaded_asset_is_found_by_its_id_or_key():
    edl = {"music": []}
    for ref in ("44630", "music/6534/velocity.mp3"):
        items, _n = rhythm_tools.find_music(Ctx(edl), edl, ref)
        assert items == [{"id": None, "storage_key": UPLOAD["storage_key"],
                          "unplaced": True}]


def test_plan_to_music_lays_an_unplaced_upload_first(monkeypatch):
    edl = {"music": []}
    ctx = Ctx(edl)
    laid = []

    def add_music(c, key, **k):
        laid.append(key)
        c._edl = {"music": [{"id": "mus1", "storage_key": key,
                             "provenance": "user_upload"}]}
        return "EDL v3 -> v4: music"
    monkeypatch.setattr(agent_tools, "add_music", add_music)
    new, note = montage_tools.place_named_music(ctx, edl, "44630")
    assert laid == [UPLOAD["storage_key"]]
    assert "Placed the uploaded track" in note and new["music"][0]["id"] == "mus1"
    assert montage_tools._user_music(new, "44630", ctx)[0]["id"] == "mus1"


def test_the_users_own_upload_is_named_before_any_web_search(monkeypatch):
    """p6534: the named song was uploaded as an mp3; find_song went to
    YouTube because nothing showed the upload. The upload now leads."""
    up = dict(UPLOAD, meta={"filename": "Take Me in Your Arms.mp3"})

    class D:
        def run(self, fn, *a, **k):
            return [up]
    ctx = Ctx({"music": []})
    ctx.db = D()
    line = agent_tools.project_audio_line(ctx)
    assert "Take Me in Your Arms.mp3" in line and UPLOAD["storage_key"] in line
    monkeypatch.setattr(agent_tools, "_find_song_links",
                        lambda c, q: "5 candidate link(s)")
    out = agent_tools.find_song(ctx, "Johnny Budz Take Me in Your Arms")
    assert out.index(UPLOAD["storage_key"]) < out.index("candidate link")
    ctx._edl = {"music": [{"id": "mus1", "storage_key": UPLOAD["storage_key"]}]}
    assert agent_tools.project_audio_line(ctx) == ""      # already in the edit
