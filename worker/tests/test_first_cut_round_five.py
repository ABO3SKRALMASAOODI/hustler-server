import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def test_action_follow_decodes_and_finds_a_real_subject(tmp_path):
    import first_cut_visual
    path = str(tmp_path / "subject.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=white:s=320x180:r=25:d=2,drawbox=x=225:y=64:w=35:h=43:color=red:t=fill",
                    "-c:v", "libx264", path], check=True)
    spans = first_cut_visual.action_spans({}, path, [[0, 2]], .316, deadline=time.monotonic()+15)
    assert len(spans) == 1
    assert all(key[1] > .6 for key in spans[0]["k"])


def test_native_slide_survives_a_longer_keep_with_its_original_frame_range():
    from timeline import Timeline, remap_program_items
    old, new = [[0., 2.], [3., 8.]], [[0., 2.12], [3., 8.]]
    edl = {"keep": new, "overlays": [
        {"id": "ov.slide", "kind": "image", "start": 1., "duration_s": 2.},
        {"id": "cd.slide.photo", "kind": "video", "start": 1., "duration_s": 2., "source_start_s": 3.}],
        "texts": [{"id": "tx.slide.print.0", "text": "Read me", "start": 1., "end": 3.}]}
    remap_program_items(edl, Timeline(old), Timeline(new))
    page, photo = edl["overlays"]
    line, = edl["texts"]
    assert line["start"] == photo["start"] == page["start"]
    assert line["end"] == pytest.approx(page["start"] + page["duration_s"])
    assert photo["duration_s"] == page["duration_s"] == pytest.approx(2.12)
    assert photo["duration_s"] * photo["rate"] == pytest.approx(2.)


def test_source_overlay_abuts_its_keep_and_resumes_after_frames_already_played():
    from score.lower import align_spine_pictures
    pictures = [{"id": "ov.dialog", "asset_key": "main", "start": .6, "duration_s": .63, "source_start_s": 20.},
                {"id": "ov.chat", "asset_key": "main", "start": 1.57, "duration_s": .8, "source_start_s": 101.10}]
    edl = {"keep": [[60.,61.24], [101.15,104.]], "overlays": pictures}
    align_spine_pictures(edl, 30)
    assert pictures[0]["start"] + pictures[0]["duration_s"] == pytest.approx(1.24)
    assert pictures[1]["source_start_s"] == pytest.approx(101.48)
    assert pictures[1]["source_start_s"] + pictures[1]["duration_s"]*pictures[1]["rate"] == pytest.approx(101.90)


def test_caption_receipt_and_display_use_same_dictionary_words():
    import agent_tools
    import script_words
    rows = [dict(w=t, t0=n*.15, t1=(n+1)*.15) for n,t in enumerate(["ถึง","คม","ชัด","มาก"])]
    index = {"words": rows, "language": "th", "sentences":[{"text": "ถึง คม ชัด มาก"}]}
    planned = script_words.first_cut_index(index)
    assert "คมชัด" in [w["w"] for w in planned["words"]]
    assert agent_tools._unmatched_caption_fixes(SimpleNamespace(index=index), {"keep": [[0, 1]]},
                                                [{"from": "คมชัด", "to": "ชัดเจน"}]) == []


def test_first_film_single_chapter_keeps_its_label():
    from score.compiler import number_chapters
    items = [{"chapter": ("a", "{n:02d} SHUTTER", 1), "f": [10, 50], "t": "01 SHUTTER"}]
    number_chapters(items, first_film=True)
    assert items[0]["t"] == "SHUTTER"


@pytest.mark.parametrize("reap", ["fail_ceilinged_jobs", "fail_exhausted_jobs"])
def test_exhausted_repair_finishes_the_asset_state(reap, monkeypatch):
    import db
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [{"id": 45, "payload": {"repair_proxy_audio": True}}]
    monkeypatch.setattr(db, "remote_executions_table_ready", lambda conn: False)
    monkeypatch.setattr(db, "recover_unstarted_box_waits", lambda conn: None)
    assert getattr(db, reap)(conn) == cur.fetchall.return_value
    sql, params = cur.execute.call_args.args
    assert "audio_repair_error" in sql and params == ([45],)


def test_known_silent_repair_returns_before_decoding_or_transcription():
    import db, indexer
    functions = []
    def run(fn, *args):
        functions.append(fn)
        if fn == db.get_asset:
            return dict(kind="original", id=5, meta={"source_has_audio": False})
        assert fn == db.update_asset_meta
    result = indexer.run_index_job(SimpleNamespace(run=run), {
        "id": 3, "project_id": 4, "payload": {"asset_id": 5, "repair_proxy_audio": True}})
    assert result == {"source_has_audio": False}
    assert functions == [db.get_asset, db.update_asset_meta]


def test_repair_registers_the_same_proxy_picture_with_real_audio(tmp_path, monkeypatch):
    import db, indexer, media
    original, proxy = str(tmp_path/"original.mp4"), str(tmp_path/"silent.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
                    "-c:a", "aac", original], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=20:d=1",
                    "-c:v", "libx264", proxy], check=True)
    registered = []
    def run(fn, *args, **kwargs):
        if fn == db.latest_asset:
            return dict(storage_key=proxy, duration_s=1.)
        if fn == db.insert_asset:
            registered.append((args, kwargs))
    monkeypatch.setattr(indexer.storage, "presign_get", lambda k: k)
    monkeypatch.setattr(indexer.storage, "upload_file", lambda *args: None)
    monkeypatch.setattr(indexer, "_cancelled", lambda db: False)
    local = indexer._repair_proxy_sound(SimpleNamespace(run=run), {"project_id": 4},
                                        {"storage_key": original, "id": 5}, str(tmp_path))
    def packets(path):
        return subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
                                        "-show_entries", "packet=data_hash", "-show_data_hash", "sha256", path])
    assert packets(local) == packets(proxy)
    assert media.probe(local)["has_audio"] and registered[0][1]["width"] == 160


def test_mastered_tick_reaches_six_db_over_simultaneous_audio(tmp_path):
    import first_film_sound
    import renderer
    import sound_library
    source, output = str(tmp_path/"take.mp4"), str(tmp_path/"film.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=160x90:r=25:d=3",
                    "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.55:duration=3:seed=10",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest", source], check=True)
    sid = "tick_1"
    key = sound_library.asset_key(1, sid)
    cue = {"id": "click", "at": 1., "storage_key": key, "gain_db": -14.}
    edl = {"keep": [[0., 3.]], "sfx": [cue], "master": {"loudness": "social", "measure_cue_bed": True}}
    renderer.render_edl(edl, {"video": {"duration": 3.}}, source, output, str(tmp_path), True,
                        asset_locals={key: sound_library.path(sid)}, suppress_outro=True)
    level, = first_film_sound.encoded_cue_levels(output, [cue], {key: sound_library.path(sid)})
    assert level["over_residual_db"] >= 6


def test_raw_native_timestamp_survives_picture_and_card_lowering(tmp_path):
    from score import lower
    asset = {"kind":"video", "path":"source.mp4", "w":320, "h":180, "dur":34}
    shot = {"id":"cut", "k":"shot", "pic":"main", "src":[31.4946, 32.4946],
            "f":[0,25], "crop":[.35,0.,.65,1.]}
    card = dict(shot, k="card", id="slide.photo", w=.5, h=.4, x=.5, y=.5)
    l1 = {"fps":25,"frame":[180,320],"items":[shot, card],"assets":{"main":asset}, "spine":[]}
    bake = lower.Bake(str(tmp_path))
    pictures, _, _, _ = lower.lower_pictures(l1, str(tmp_path), bake, {})
    cards = lower.lower_cards(l1, str(tmp_path), bake, {})
    assert pictures[0]["source_start_s"] == cards[0]["source_start_s"] == 31.4946


def test_unrelated_caption_survives_a_first_film_chapter():
    from score.compiler import yield_to_display
    chapter = {"id":"chapter", "k":"word", "role":"big", "t":"SHUTTER", "f":[0,50]}
    words = [{"id":f"c.p{i}", "chunk":"c", "k":"word", "role":"cap", "t":word,"f":[i*8,40]}
             for i,word in enumerate(["the", "sensor", "opens"])]
    ctx = SimpleNamespace(items=[chapter, *words], index={"first_film": True})
    yield_to_display(ctx)
    assert [i["t"] for i in ctx.items[1:]] == ["the", "sensor", "opens"]


def test_reflow_keeps_the_advances_of_a_mixed_script_row():
    from score.compiler import reflow_x
    parts = [("เห็น","v"), ("ชัด","v"), ("HD","v")]
    row = [(0,38.,8.), (1,46.,5.), (2,54.,8.)]
    ctx = SimpleNamespace(W=100)
    xs = reflow_x(ctx, {"off":3}, row, parts, [0,1,2], 1, 1, 0)
    assert xs == pytest.approx([.515,.46])


def test_plain_paper_slide_with_print_needs_no_placeholder_photo():
    import numpy as np
    from score.source_slides import printed_layout
    frame = np.full((100,200,3), [33,50,18], np.uint8)
    frame[20:25,14:170] = 240
    layout = printed_layout(frame, {"text_geometry":[[.07,.2,.85,.25]]})
    assert layout == {"paper":"#123221","text_only":True}


def test_finished_wordless_first_cut_can_adopt_an_already_completed_repair(monkeypatch):
    import db
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.rowcount = 1
    cur.fetchone.side_effect = [
        {"id": 8,"project_id": 7,"user_id": 6,"repair": "indexed"},
        {"result": {"planning_state":{"base_version": 1, "scout":{"hook_title":"OPEN"}}}}]
    monkeypatch.setattr(db, "latest_edl", lambda c,p: {"version":4})
    jobs = []
    monkeypatch.setattr(db, "enqueue_job", lambda c,p,u,kind,body: jobs.append(body) or 9)
    result = {"status":"first_cut", "outcome":"fulfilled", "edl_version":4, "first_cut":{"planned_with_audio":False}}
    assert db.finish_job(conn, 3, "done", result=result)
    assert jobs == [{"first_cut":True,"trial_lane":True,"replan_version":4,
                     "previous_plan":{"base_version":1,"scout":{"hook_title":"OPEN"}}}]


def test_pixel_demo_uses_the_speaker_and_then_the_same_picture_in_blocks(tmp_path):
    from score import compiler, lower
    ctx = SimpleNamespace(index={"first_film_pixel_words":[2,2]}, wf_any={2:25}, fps=25)
    film = {"spine":[{"f":[0,75],"src":[10.,13.]}], "fps":25, "frame":[180,320],
            "items":[{"id":"abstract", "k":"shot", "f":[0,75], "pic":"stock","src":[0.,3.], "op":[1.]*75},
                     {"id":"flash", "k":"flash", "f":[20,22], "mode":"fill", "rect":[0.,0.,1.,1.]}]}
    compiler._source_pixel_demo(ctx, film)
    shots = [it for it in film["items"] if it["k"]=="shot"]
    demo = shots[1]
    assert [it["pic"] for it in shots] == ["stock","main","stock"]
    assert not any(it["id"] == "flash" for it in film["items"])
    assert len(shots[-1]["op"]) == shots[-1]["f"][1] - shots[-1]["f"][0]
    assert demo["src"] == pytest.approx([10+f/25 for f in demo["f"]])
    assert all(a["f"][1] == b["f"][0] for a,b in zip(shots,shots[1:]))
    fx, _, _ = lower.lower_flashes(film, lower.Bake(str(tmp_path)), {})
    assert fx[0]["effect"]=="pixelate" and fx[0]["start"] >= demo["f"][0]/25 + .24
    assert fx[0]["end"] == demo["f"][1]/25


def test_audio_replan_uses_its_original_base_and_respects_intervening_edits():
    import first_cut
    from schemas import default_edl
    base = {"version":2, "json":default_edl(5)}
    film = {"version":8, "json": dict(base["json"], keep=[[1.,2.]])}
    ctx = SimpleNamespace(latest_edl=lambda: film)
    writes = []
    def apply(timeline, note, previous_row):
        writes.append(previous_row["version"])
        assert timeline == base["json"]
        ctx.latest_edl = lambda: {"version":9,"json":timeline}
    ctx.apply_score = apply
    def run(fn, project_id, version):
        assert (project_id,version)==(7,2)
        return base
    job = {"id": 3}
    plan = {"base_version":2, "score":"prior visual plan"}
    payload = {"replan_version":8,"previous_plan":plan}
    assert first_cut._start_audio_replan(ctx,SimpleNamespace(run=run),job,{"id":7},payload)
    assert ctx.first_cut_previous_plan == plan
    assert not first_cut._start_audio_replan(ctx,SimpleNamespace(run=run),job,{"id":7},payload)
    assert writes == [8]

def test_chat_focus_keeps_the_read_line_full_bleed_under_a_wider_heading():
    from score.source_guard import reading_window
    row = {"visible_text":"Chat header and message", "dense_ui":True,
           "text_geometry":[[.1,.1,.85,.15],[.43,.42,.66,.45]]}
    window = reading_window(row, .316, [], focus=[.51,.435])
    assert 0 <= window[0] <= .43 < .66 <= window[2] <= 1
    assert 0 <= window[1] <= .42 < .45 <= window[3] <= 1
    assert reading_window(row,.316,[],focus=[.9,.9]) == reading_window(row,.316,[])
