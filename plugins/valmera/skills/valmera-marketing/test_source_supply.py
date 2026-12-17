"""Marketing starts with no podcast source on disk (9 Dec 2026: `market.py` stopped with "no source clip with captions").
It must fetch one itself through the podcast workflow's fetch stage, keep it cached, and still work when sources exist.

    $PY -m pytest -q test_source_supply.py
"""
import os
import types

import test_proof as T

P = T.P
SUP = getattr(P, "SUP", None)
if SUP is None:                     # proof.py without the supply: the tests then fail on what the run does, not on an import
    import importlib.util
    _spec = importlib.util.spec_from_file_location("_wf2_source_supply_t", os.path.join(os.path.dirname(os.path.abspath(__file__)), "source_supply.py"))
    SUP = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(SUP)


def fake_source(root, vid, size=60_000_000):
    s = os.path.join(root, vid, "source")
    os.makedirs(s)
    with open(os.path.join(s, "podcast.mp4"), "wb") as f:
        f.truncate(size)
    open(os.path.join(s, "captions.en-orig.json3"), "w").write("{}")


class FakePodcast:
    """podcast.py's fetch stage and ladder, offline: search lists three videos, fetch writes a source."""
    def __init__(self):
        self.fetched = []

    def ladder(self, run, args, done, timeout=0, what=""):
        lines = "\n".join('{"id": "%s", "title": "t%s", "channel": "c", "duration": %s, "view_count": 9}' % (v, v, d)
                          for v, d in (("aaaaaaaaaaa", 3600), ("bbbbbbbbbbb", 30), ("ccccccccccc", 4000)))
        return types.SimpleNamespace(returncode=0, stdout=lines, stderr="")

    def fetch(self, run):
        self.fetched.append(run.state["video_id"])
        src = run.p("source")
        os.makedirs(src)
        video = os.path.join(src, "podcast.mp4")
        with open(video, "wb") as f:
            f.truncate(60_000_000)
        open(os.path.join(src, "captions.en.json3"), "w").write("{}")          # plain English only: renamed
        return dict(video=video, captions=os.path.join(src, "captions.en.json3"))


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "SRC_ROOT", str(tmp_path / "empty"))                 # the podcast folder: nothing in it
    monkeypatch.setattr(SUP, "CACHE_ROOT", str(tmp_path / "cache"))
    fake = FakePodcast()
    monkeypatch.setattr(SUP, "_load_podcast", lambda: fake)
    calls = []

    def ask(system, content, what, effort="medium", max_tokens=0):
        calls.append(what)
        if what == "find source searches":
            return {"queries": ["q1", "q2"]}, {}
        ids = [c["id"] for c in __import__("json").loads(content.split("# Search results\n")[1].split("\n")[0])]
        assert "bbbbbbbbbbb" not in ids                                         # 30 s: no source can be cut from it
        return {"ranked": ["ccccccccccc", "aaaaaaaaaaa"]}, {}
    return fake, ask, calls


def test_empty_pool_fetches_one_source_and_goes_on(tmp_path, monkeypatch):
    fake, ask, calls = setup(tmp_path, monkeypatch)
    assert P.sources() == []                                                    # the old code stopped here
    monkeypatch.setattr(P, "ask", ask)
    monkeypatch.setattr(P, "able_cards", lambda ctx: [dict(id="s1", look="l", hook="h")])
    monkeypatch.setattr(P, "ledger_rows", lambda ctx: [])
    monkeypatch.setattr(P, "recorded_pool", lambda srcs: {})
    monkeypatch.setattr(P, "source_look", lambda f: {})
    monkeypatch.setattr(P, "look_line", lambda l: "sharp")
    monkeypatch.setattr(P, "transcript_windows", lambda s, used: [])
    monkeypatch.setattr(P, "idea_frames", lambda menu, files: [])
    monkeypatch.setattr(P, "ref_pace", lambda: {})
    monkeypatch.setattr(P, "references", lambda: [])
    ctx = types.SimpleNamespace(args={}, workflow="wf2", state_root=str(tmp_path))
    out = {}

    def ideas_ask(system, content, what, effort="medium", max_tokens=0):
        if what == "find ideas":
            src = P.sources()[0]
            out["src"] = src
            return {"ideas": [dict(source=src["id"], t0=1, t1=30, asks=["make it vertical"], style="s1")]}, {}
        return ask(system, content, what, effort, max_tokens)
    monkeypatch.setattr(P, "ask", ideas_ask)
    got = P.ideas(ctx)
    assert fake.fetched == ["ccccccccccc"]                                      # the model's first choice
    assert out["src"]["id"] == "ccccccccccc" and out["src"]["file"].startswith(SUP.CACHE_ROOT)
    assert os.path.exists(out["src"]["captions"]) and out["src"]["captions"].endswith("captions.en-orig.json3")
    assert got["source"]["sources"] == [out["src"]["file"]]


def test_delivered_source_is_never_fetched(tmp_path, monkeypatch):
    fake, ask, _ = setup(tmp_path, monkeypatch)
    src = SUP.supply(ask, lambda v: v == "ccccccccccc", log=lambda m: None, P=fake)
    assert src["id"] == "aaaaaaaaaaa" and fake.fetched == ["aaaaaaaaaaa"]


def test_cached_source_is_reused_and_cache_stays_small(tmp_path, monkeypatch):
    fake, ask, calls = setup(tmp_path, monkeypatch)
    first = SUP.supply(ask, lambda v: False, log=lambda m: None, P=fake)
    again = SUP.supply(ask, lambda v: False, log=lambda m: None, P=fake)
    assert again == first and fake.fetched == ["ccccccccccc"]                   # no second fetch, no second model call
    extra = "defghijkl"[:SUP.CACHE_MAX_SOURCES + 1]                          # two over the bound with "c"
    for v in extra:
        fake_source(SUP.CACHE_ROOT, v * 11)
    gone = SUP.prune(keep_dir=os.path.join(SUP.CACHE_ROOT, extra[-1] * 11))
    left = [d for d in os.listdir(SUP.CACHE_ROOT) if os.path.isdir(os.path.join(SUP.CACHE_ROOT, d))]
    assert len(left) == SUP.CACHE_MAX_SOURCES and extra[-1] * 11 in left and len(gone) == 2


def test_existing_podcast_sources_still_work_without_a_fetch(tmp_path, monkeypatch):
    fake, _, _ = setup(tmp_path, monkeypatch)
    fake_source(P.SRC_ROOT, "xyz-20261001-120000")
    got = P.sources()
    assert len(got) == 1 and got[0]["file"].startswith(P.SRC_ROOT)
    assert fake.fetched == []
