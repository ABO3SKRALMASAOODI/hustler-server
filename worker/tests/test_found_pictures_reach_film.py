"""From 7 Nov to 26 Dec 2026 no found photo or clip reached any customer's first film (198 films in 30 days).

The Director hands each candidate to the egress lane with its decoded thumbnail still on it; the request is JSON,
so every one was refused before it was sent, and the refusal was kept only in a container's log. Replays fetch in
their own process and never met it.
"""
import json
import threading
from types import SimpleNamespace

import pytest
from PIL import Image

import llm
import media
import motion_judge
import remote
import stock
import storage
import url_media
from score import film, supply


def candidate(kind="video"):
    return {"id": "pexels:video:1", "provider": "pexels", "kind": kind, "width": 1080, "height": 1920, "duration_s": 12,
            "_files": [{"link": "https://cdn/1.mp4", "width": 1080, "height": 1920}], "_url": "https://cdn/1.jpg",
            "_thumb": "https://cdn/t.jpg", "_wish": 0, "_img": Image.new("RGB", (40, 70))}


@pytest.fixture
def box(monkeypatch):
    """The box launch up to the wire: the body is encoded exactly as requests encodes it."""
    sent = []

    def run(job):
        sent.append(json.loads(json.dumps(remote._job_payload(job), allow_nan=False)))
        return {"ok": True, "storage_key": "fetched/5/stock/a.mp4", "width": 1080, "height": 1920, "duration_s": 12, "fps": 30}
    monkeypatch.setattr(remote, "stock_acquire_available", lambda: True)
    monkeypatch.setattr(remote, "_run_across_media_egress", run)
    return sent


@pytest.mark.parametrize("kind", ["video", "photo"])
def test_a_candidate_with_its_thumbnail_reaches_the_fetch(box, monkeypatch, tmp_path, kind):
    monkeypatch.setattr(storage, "download_to", lambda key, local: None)
    c = candidate(kind)
    got = film._acquirer(SimpleNamespace(project_id=5), None, {"user_id": 7, "payload": {"execution_policy": "redesign"}}, str(tmp_path))(c)
    assert got["storage_key"] == "fetched/5/stock/a.mp4"
    item = box[0]["payload"]["item"]
    assert "_img" not in item
    assert {k: v for k, v in c.items() if k != "_img"} == item      # everything the fetch reads went along
    assert c["_img"] is not None                                     # the caller still saves its still from it


@pytest.mark.parametrize("review,profiles", [(False, 0), (True, 1)])
def test_the_motion_profile_belongs_to_the_review(monkeypatch, tmp_path, review, profiles):
    """4 to 17 s of CPU a clip on the box, read by nobody when no review was asked for."""
    ran = []
    monkeypatch.setattr(url_media.config, "TMP_DIR", str(tmp_path))

    def download(item, path, w, h):
        with open(path, "wb") as f:
            f.write(b"clip")
    monkeypatch.setattr(stock, "download", download)
    monkeypatch.setattr(media, "probe", lambda p: {"width": 1080, "height": 1920, "duration": 12.0, "fps": 30})
    monkeypatch.setattr(media, "frame_at", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no frame")))
    monkeypatch.setattr(motion_judge, "analyze_video", lambda *a, **k: ran.append(1) or {"m": 1})
    monkeypatch.setattr(storage, "exists", lambda k: True)
    got = url_media.run_stock_acquire_job(None, {"project_id": 5, "payload": {"item": {"id": "x", "kind": stock.KIND_VIDEO}, "review": review}})
    assert got["ok"] and got["width"] == 1080 and len(ran) == profiles


def test_the_look_and_the_check_are_recorded_like_the_turns_own_calls(monkeypatch, tmp_path):
    """Neither had a row in llm_calls, so the missing pictures could not be seen from the ledger either."""
    recorder, seen = object(), {}

    def note(name):
        seen[name] = (llm.get_recorder(), threading.current_thread() is threading.main_thread())
    monkeypatch.setattr(supply, "look", lambda *a, **k: note("look") or ([], 0.0))

    def stream(*a, purpose, **k):
        note(purpose)
        raise RuntimeError("down")
    monkeypatch.setattr(supply.call, "stream", stream)
    monkeypatch.setattr(supply, "pair_board", lambda *a: Image.new("RGB", (8, 8)).save(a[-1]))
    monkeypatch.setattr(supply, "wish_second", lambda *a: 0.0)
    prev = llm.get_recorder()
    llm.set_recorder(recorder)
    try:
        supply.look_all(str(tmp_path), [candidate()], [{}], 1e12)
        supply.check_fit(str(tmp_path), [{"id": 0, "wish": 0, "path": "p.jpg"}], [{"want": "a cup"}], 1e12)
    finally:
        llm.set_recorder(prev)
    assert seen == {"look": (recorder, False), "director_bin_check": (recorder, False)}


def test_the_job_record_says_where_the_pictures_were_lost():
    doc = {"usage": {"candidates": 9, "seconds": 21.0, "counts": {"offered": 0, "kept": 0, "designed": 0, "named": 0, "own": 0}},
           "wishes": [{"wish": 0, "errors": ["coffee: over budget", "acquire pexels:video:1: box: no"]}, {"wish": 1, "errors": []}, {"look_error": "late"}]}
    got = supply.summary(doc)
    assert (got["wishes"], got["candidates"], got["offered"], got["kept"], got["errors"]) == (2, 9, 0, 0, 3)
    assert "acquire pexels:video:1: box: no" in got["why"] and json.dumps(got)
    assert supply.summary(None) is None


def test_the_reply_counts_the_pictures_on_screen():
    """#3602, p6718: its one picture was taken out by the placement check and the reply still counted it."""
    bin_doc = {"items": [{"id": 0}, {"id": 1}, {"id": 2}]}
    take = {"k": "shot", "pic": "main"}
    assert film._applied({}, {"items": [take]}, bin_doc) == ["a directed cut"]
    once = [take, {"k": "shot", "pic": "bin:1"}, {"k": "shot", "pic": "bin:1@0.5"}]
    assert "1 found picture" in film._applied({}, {"items": once}, bin_doc)
    assert "2 found pictures" in film._applied({}, {"items": once + [{"k": "card", "framed": "bin:2"}]}, bin_doc)


def test_a_late_fetch_says_so_in_the_job_record(monkeypatch, tmp_path):
    """A timeout has no text of its own: 21 of 21 fetches of a replay were recorded with an empty reason."""
    (tmp_path / "index.json").write_text(json.dumps({"words": []}))
    monkeypatch.setattr(supply, "search_wish", lambda *a: ([{k: v for k, v in candidate().items() if k != "_img"}], [], 0.1))
    monkeypatch.setattr(supply, "search_thing", lambda *a, **k: [])
    monkeypatch.setattr(supply, "name_wishes", lambda work, wishes, about="": ([[] for _ in wishes], 0.0))
    monkeypatch.setattr(supply, "own_moments", lambda *a, **k: ([], 0.0))
    monkeypatch.setattr(supply, "own_views", lambda *a, **k: ([], 0.0))
    monkeypatch.setattr(supply, "reads_for", lambda work, wishes, per: ([None] * len(wishes), 0.0))
    monkeypatch.setattr(supply, "fetch_stills", lambda cands, tmp: [dict(c, _img=Image.new("RGB", (40, 70))) for c in cands])
    monkeypatch.setattr(supply, "look", lambda *a, **k: ([{"c": 0, "wish": 0, "what": "a cup"}], 0.0))

    def late(c):
        raise TimeoutError()
    doc = supply.run(str(tmp_path), {"wishes": [{"at": "1", "want": "a cup", "q": ["cup"]}]}, {"dur": 5.0, "accents": []}, late, 1e12)
    got = supply.summary(doc)
    assert got["candidates"] == 1 and got["offered"] == 0 and got["why"] == ["acquire pexels:video:1: late (TimeoutError)"]
