"""p6756 (#2116): the one cutaway of a talking head was turned down by the picture check and nothing took its
place. A talking film's rejected picture is replaced by the next one found for the same words and checked again."""
from types import SimpleNamespace as NS


def test_talking_picture_check_replaces_a_rejected_cutaway(monkeypatch):
    import device_planner
    import first_cut_visual as visual
    import media_cache
    import stock
    edl = {"keep": [[0, 20]], "fx": []}
    ctx = NS(latest_edl=lambda: {"json": edl}, index={}, workdir=".")
    monkeypatch.setattr(stock, "video_available", lambda: True)
    monkeypatch.setattr(visual, "keyed_video_providers", lambda: ["pexels"])
    monkeypatch.setattr(media_cache, "lease", lambda *a: "local.jpg")
    monkeypatch.setattr(visual.subprocess, "run", lambda *a, **kw: NS(stdout=b"jpg"))
    monkeypatch.setattr(device_planner, "program_words", lambda edl, index: [{"w": "robote", "t0": 7.0, "t1": 7.5}])
    checks = []

    def judge(parts, spend, **kw):
        checks.append(1)
        return '{"keep":[1]}' if len(checks) == 2 else '{"drop":[1]}'
    monkeypatch.setattr(visual, "_broll_check_openai", judge)
    sourced = []

    def run(ctx, steps, tool, args, started):
        if tool == "remove_broll":
            edl["fx"] = [it for it in edl["fx"] if it["id"] not in args["ids"]]
            return
        spec, = args["moments"]
        sourced.append(spec)
        edl["fx"].append({"id": f"br{len(sourced)}", "start": spec["at"], "end": spec["at"] + spec["duration_s"],
                          "type": "broll", "media": "still", "source": {"asset_key": "local"},
                          "credit": {"page_url": f"page{len(sourced)}"}, "moment": spec["purpose"]})
    got = visual.place_broll(ctx, [], 0, run, [(7, 9, "robote", "truck driver at work")], 2, {"usd": 0})
    assert len(checks) == 2
    assert sourced[-1].get("exclude_url") == "page1"
    assert [it["credit"]["page_url"] for it in edl["fx"]] == ["page2"]
    assert got
