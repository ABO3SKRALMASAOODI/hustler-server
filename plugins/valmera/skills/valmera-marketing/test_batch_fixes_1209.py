"""Causes in the independent rating of the Marketing batch of 9-10 Dec 2026 (delivery-ratings/marketing-1209/RATING.md),
fixed at their source (offline: no model, no stack, no render). Each test fails on the code that made the batch.

1. The Studio beat printed the local queue's time ("23 / 35 / 27 MIN LATER", "Waiting in line to be analyzed").
2. The raw clip was a sliver behind the export in the opening split, covered from 0.5 s (02) and 1.0 s (04).
3. The delivered "after" carried no captions (4 of 5) and kept a 2.6 s dead pause: the typed sentence asked one element.
4. SOURCES.md never named the source recording, nor credited the export's pictures.
5. One source (PHpsdIHpLUE) for the whole batch.
"""
import json
import os
import types

import source_supply as SUP
import studio as S
from test_devices import EDL_B, EXPORT, LIB, TYPED, UI, UPLOAD
from test_proof import P

D, F = P.D, P.F
FPS = 30
HERE = os.path.dirname(os.path.abspath(__file__))


# ----------------------------------------------------------------- 1. the product's work time, never the queue's

def test_the_label_is_the_products_work_time_never_the_queues():
    # film 03 (records/03.json): first_result_s 2112 s on a stack shared by five sessions; the old label said "35 MIN"
    assert P.later_label(dict(first_result_s=2112.0)) is None                    # no work clock: no wait text
    assert P.later_label(dict(first_result_s=2112.0, first_result_work_s=171.0, first_result_shared_s=0.0)) == "3 MIN"
    assert P.later_label(dict(first_result_s=1356.4, first_result_work_s=38.0, first_result_shared_s=2.0)) == "38 SEC"


def test_the_job_clock_counts_only_running_seconds():
    now = [0.0]
    # the index waits 600 s in line, runs 120 s, the agent turn waits 300 s, runs 60 s
    timeline = [(0, "queued"), (600, "running"), (720, "queued"), (1020, "running"), (1080, "done")]

    def jobs(pid):
        state = [s for t, s in timeline if t <= now[0]][-1]
        return [dict(id=1, type="index", state=state)]
    clock = S.JobClock(jobs, lambda: now[0])
    for t in range(0, 1100, 5):
        now[0] = float(t)
        clock.sample(7)
    spans = clock.close()
    assert S.work_seconds(spans, 0.0, 1080.0) == 180.0                           # 2112 s of wall time would be the queue's
    assert S.work_seconds(spans, 0.0, 700.0) == 100.0
    assert S.work_seconds([], 0.0, 10.0) == 0.0 and S.work_seconds(spans, None, 5) is None


def test_the_sentence_is_typed_once_the_product_has_the_clip_in_hand():
    now, states, ui = [0.0], ["queued"] * 4 + ["running"], [True, True, False]
    polls = []

    def jobs(pid):
        polls.append(now[0])
        return [dict(type="index", state=states[min(len(polls) - 1, len(states) - 1)])]

    def sleep(s):
        now[0] += s
    waited = S.wait_out_queue(jobs, 7, lambda: now[0], sleep, 3600, ui_queued=lambda: ui.pop(0))
    assert len(polls) == 5 and waited == 5.0                                     # 4 s in line, then the Studio's own screen
    assert not ui                                                                # "Waiting in line" gone before the first word


# ----------------------------------------------------------------- 2. the raw clip whole beside the export

def test_the_raw_clip_is_whole_and_labelled_beside_the_export_for_the_whole_split():
    hook = [11.6, 11.6 + D.SPLIT_S]
    l1, beats = D.showcase(upload=UPLOAD, export=EXPORT, edl_b=EDL_B, typed=TYPED, window=[0.0, 18.58], hook=hook, ui=UI,
                           page=UI["site"], lib=LIB, lead_f=3, later="3 MIN", proof_at=hook[0] + 0.3)
    split = beats["devices"][0]
    up, ex = split["upload_box"], split["export_box"]
    assert D.SPLIT_S >= 3.3                                                      # 05's stacked opening read in 3.3 s
    assert up[3] <= ex[1]                                                        # stacked, never overlapping
    assert all(0.0 <= v <= 1.0 for v in up + ex) and (up[2] - up[0]) * 1080 >= 600   # the raw clip at a readable width
    card = next(it for it in l1["items"] if it["id"] == "sp.ex")
    n = split["frames"][1] - split["frames"][0]
    scale = card.get("s") if isinstance(card.get("s"), list) else [card.get("s", 1.0)] * n
    for s in scale:                                                              # the export never grows over the raw clip
        assert ex[1] - (ex[3] - ex[1]) * (s - 1) / 2 >= up[3] - 1e-6
    labels = {t["t"]: t for t in split["texts"]}
    assert set(D.SPLIT_LABELS) <= set(labels)
    for t in labels.values():
        assert t["f"] == split["frames"]                                         # labelled for the whole split
        assert t["y"] - t["cap_px"] / 1920 > D.MARK[3]                           # under the watermark's band


# ----------------------------------------------------------------- 3. the sentence asks for the whole edit

def test_the_typed_sentence_asks_for_the_whole_edit_and_the_check_holds_the_product_to_it(monkeypatch):
    seen = {}
    monkeypatch.setattr(P, "able_cards", lambda ctx: [dict(id="reel", look="l", hook="h")])
    monkeypatch.setattr(P, "sources", lambda: [dict(id="hd", file="/x/hd.mp4")])
    monkeypatch.setattr(P, "ledger_rows", lambda ctx: [])
    monkeypatch.setattr(P, "transcript_windows", lambda s, used: [])
    monkeypatch.setattr(P, "references", lambda: [])
    monkeypatch.setattr(P, "ref_pace", lambda: {})
    monkeypatch.setattr(P, "source_look", lambda path, *a, **k: {})
    monkeypatch.setattr(P, "look_line", lambda l: "sharp")
    monkeypatch.setattr(P, "idea_frames", lambda menu, files: [])

    def ask(system, content, **kw):
        seen.update(content=content)
        return dict(ideas=[dict(title="t", source="hd", asks=["Title DARK ENERGY when he says it", "b"],
                                must_see=[["DARK ENERGY title"]], style="reel")]), dict(usd=0)
    monkeypatch.setattr(P, "ask", ask)
    got = P.ideas(types.SimpleNamespace(workflow="wf2", args={}))
    text = seen["content"] if isinstance(seen["content"], str) else seen["content"][0]["text"]
    assert P.WHOLE_EDIT_ASK in text and "under 80 characters" not in text
    must = got["ideas"][0]["must_see"]
    assert len(must) == 2 and all(x in m for m in must for x in P.WHOLE_EDIT_SEE)   # captions and no dead pause, every ask
    assert must[0][0] == "DARK ENERGY title"


# ----------------------------------------------------------------- 4. SOURCES.md credits the source and the pictures

def _market():
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("marketing_cli_1209", os.path.join(HERE, "market.py"))
    m = module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_sources_md_names_the_source_recording_and_credits_every_picture(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(os.path.join(os.path.dirname(HERE), "_shell"))
    src = tmp_path / "cache" / "PHpsdIHpLUE" / "source"
    src.mkdir(parents=True)
    (src / "info.json").write_text(json.dumps(dict(id="PHpsdIHpLUE", channel="The Diary Of A CEO",
                                                   title="Neil deGrasse Tyson: The Whistleblowers Were Right About Aliens",
                                                   webpage_url="https://www.youtube.com/watch?v=PHpsdIHpLUE")))
    rec_dir = tmp_path / "rec"
    (rec_dir / "edl").mkdir(parents=True)
    edl = dict(inserts=[dict(asset_key="fetched/2/stock/aa.mp4", start=5.6, duration_s=1.3)],
               overlays=[dict(asset_key="fetched/2/broll/bb.jpg", start=8.8, duration_s=1.6,
                              credit=dict(line="by Jo, Pexels License (pexels)", license="Pexels License",
                                          page_url="https://www.pexels.com/video/1/", provider="pexels"))],
               captions=dict(asset_key="uploads/2/original.mp4"))
    (rec_dir / "edl" / "v012.json").write_text(json.dumps(edl))
    rec = dict(journey=str(rec_dir / "journey.json"), source=dict(file=str(src / "podcast.mp4"), t0=2409.03, t1=2439.83),
               assets=[dict(kind="original", storage_key="uploads/2/original.mp4", meta=dict(filename="clip.mp4")),
                       dict(kind="video_clip", storage_key="fetched/2/stock/aa.mp4",
                            meta=dict(description="space shuttle launch", credit="NASA", license="Public domain",
                                      page_url="https://images.nasa.gov/x", provider="nasa"))])
    pics = P.export_pictures(rec, dict(edl_version=12))
    assert [p["asset"] for p in pics] == ["fetched/2/stock/aa.mp4", "fetched/2/broll/bb.jpg"]     # never the upload itself
    rc = dict(source=rec["source"], source_credit=SUP.source_credit(rec["source"]), pictures=pics, typed="x", exports=[])
    folder = tmp_path / "film"
    folder.mkdir()
    (folder / "film.json").write_text(json.dumps(dict(script=dict(script={}), checks=dict(marketing=dict(receipts=rc)))))
    _market().sources_md(str(folder))
    md = (folder / "SOURCES.md").read_text()
    assert "The Diary Of A CEO" in md and "Whistleblowers Were Right About Aliens" in md
    assert "https://www.youtube.com/watch?v=PHpsdIHpLUE" in md and "40:09-40:40" in md
    assert "space shuttle launch (NASA; Public domain)" in md and "https://images.nasa.gov/x" in md
    assert "Pexels License" in md and "https://www.pexels.com/video/1/" in md
    # a film.json written before the credit was recorded still names its source from the path
    (folder / "film.json").write_text(json.dumps(dict(checks=dict(marketing=dict(receipts=dict(
        source=dict(file="/gone/source_cache/PHpsdIHpLUE/source/podcast.mp4", t0=1351.11, t1=1383.99)))))))
    _market().sources_md(str(folder))
    assert "https://www.youtube.com/watch?v=PHpsdIHpLUE, the stretch 22:31-23:04" in (folder / "SOURCES.md").read_text()


# ----------------------------------------------------------------- 5. a batch from different sources

def test_a_batch_draws_its_films_from_different_sources(monkeypatch):
    pool = [dict(id="PHpsdIHpLUE", file="/c/PHpsdIHpLUE/source/podcast.mp4", captions="c")]
    fetched = []

    def supply(ask, taken, prompt, log=print, fresh=False):
        assert fresh                                                               # the cache already holds one: fetch anew
        vid = f"vid{len(fetched):08d}"
        assert not taken(vid) and taken("PHpsdIHpLUE")
        fetched.append(vid)
        pool.append(dict(id=vid, file=f"/c/{vid}/source/podcast.mp4", captions="c"))
        return pool[-1]
    monkeypatch.setattr(P, "sources", lambda: list(pool))
    monkeypatch.setattr(P.DL, "find", lambda keys: (None, None))
    ctx = types.SimpleNamespace(workflow="wf2", log=lambda m: None)
    srcs = P.batch_sources(ctx, pool[:1], 5, supply=supply)
    assert len({s["id"] for s in srcs}) == 5 and len(fetched) == 4
    assert SUP.CACHE_MAX_SOURCES >= 5                                              # the cache keeps a batch's sources

    def broken(*a, **k):
        raise RuntimeError("no source could be fetched")
    assert P.batch_sources(ctx, pool[:1], 5, supply=broken) == pool[:1]           # the batch goes on with what it has
    ideas = [dict(title=f"{s}{k}", source=s) for s, k in (("a", 1), ("a", 2), ("a", 3), ("b", 1), ("c", 1))]
    assert [i["source"] for i in P.spread_by_source(ideas)][:3] == ["a", "b", "c"]
