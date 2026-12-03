from types import SimpleNamespace

import numpy as np
import pytest

from score import compiler, picture_cuts, source_guard


def test_reading_column_preserves_full_lines_without_fitting_the_desktop():
    row = {"visible_text": "Instructions", "dense_ui": True, "text_geometry": [
        [.02,.2,.2,.23], [.4,.18,.79,.22], [.4,.3,.76,.33], [.41,.5,.57,.54]]}
    column = source_guard.reading_window(row, 9/16/(16/9), [])
    assert .2 < column[0] <= .4 < .79 <= column[2] < .9
    assert column[1] < .18 and column[3] > .54
    dialog = source_guard.reading_window(row, 9/16/(16/9), [], [.02,.17,.2,.3])
    assert dialog[2] < column[0]
    assert source_guard.reading_window(dict(row, visible_text=""), .316, []) is None


def test_wide_subtitles_and_subject_fit_in_same_source_window():
    row = {"visible_text":"Two lines", "text_geometry":[[.15,.77,.85,.83]]}
    rect = source_guard.reading_window(row, .316, [[.02,.24,.29,.55]])
    assert rect[0] <= .02 and rect[2] >= .85


def test_short_screen_push_reaches_target_and_holds_it():
    from first_cut_visual import screen_keyframes
    track = screen_keyframes([(0, [.3,.2,.69,.4], 2.5)], 3.53, 0)
    assert track[0]["strength"] < track[1]["strength"] == track[-1]["strength"]
    assert track[1]["t"] < 1 and track[-1]["t"] == 3.53


def test_source_dissolve_becomes_clean_frames_on_the_same_audio_clock():
    a, b = np.random.default_rng(2).integers(0, 255, (2,30,50,3), dtype=np.uint8)
    mixed = [((1-u)*a+u*b).astype(np.uint8) for u in np.linspace(0,1,16)]
    frames = [a]*15 + mixed + [b]*15
    spans = picture_cuts.baked_dissolves(frames, 15, [[1,2]])
    assert len(spans) == 1
    l1 = {"items":[{"id":"take","k":"shot","pic":"main","src":[0,3],"f":[0,90]}]}
    picture_cuts.cut_dissolves(l1, spans, 3, 30)
    shots = l1["items"]
    assert all(left["f"][1] == right["f"][0] for left, right in zip(shots, shots[1:]))
    assert shots[0]["f"][0] == 0 and shots[-1]["f"][1] == 90
    assert all(e <= spans[0][0]+1e-6 or s >= spans[0][1]-1e-6 for s,e in (it["src"] for it in shots))
    # a 1 s dissolve is not held (a held picture is a freeze): its mixed seconds leave the piece and the clean
    # seconds play evenly across the same frames, so nothing repeats and the clock never stops
    assert not any(it.get("source_hold") for it in shots)
    assert sum(it["src"][1] - it["src"][0] for it in shots) < 3 - spans[0][1] + spans[0][0] + 1e-6


def test_a_dissolve_the_voice_speaks_across_plays_as_recorded():
    l1 = {"items":[{"id":"take","k":"shot","pic":"main","src":[0,3],"f":[0,90]}]}
    picture_cuts.cut_dissolves(l1, [(1.0, 1.9)], 3, 30, spoken=[(1.2, 1.5)])
    assert l1["items"] == [{"id":"take","k":"shot","pic":"main","src":[0,3],"f":[0,90]}]


def test_a_short_dissolve_still_holds_a_clean_frame():
    l1 = {"items":[{"id":"take","k":"shot","pic":"main","src":[0,3],"f":[0,90]}]}
    picture_cuts.cut_dissolves(l1, [(1.0, 1.13)], 3, 30)
    assert sum(it.get("source_hold", False) for it in l1["items"]) == 2


def test_counter_starts_on_first_frame_and_holds_exact_destination(monkeypatch):
    out = []
    ctx = SimpleNamespace(index={"first_film":True}, fps=30, dur_f=90, governed=True)
    monkeypatch.setattr(compiler, "span_of", lambda *_: (0, 90))
    monkeypatch.setattr(compiler, "display", lambda c,i,t,a,b,*args: out.append((a,b,t)))
    monkeypatch.setattr(compiler, "g_snd", lambda *_: None)
    compiler.g_counter(ctx, SimpleNamespace(id="demo"), {"_gid":"demo.counter","from":1920,
                        "to":3840,"fmt":"{n} × 2160","step":2}, 0)
    assert out[0][0:3:2] == (0, "1920 × 2160")
    assert out[-1][2] == "3840 × 2160" and out[-1][1]-out[-1][0] >= 45
    assert all(a[1]==b[0] for a,b in zip(out,out[1:]))


def test_literal_clock_counts_until_its_written_value(monkeypatch):
    out = []
    ctx = SimpleNamespace(index={"first_film": True}, fps=30, dur_f=90, governed=True)
    monkeypatch.setattr(compiler, "span_of", lambda *_: (0, 90))
    monkeypatch.setattr(compiler, "display", lambda c,i,t,a,b,*args: out.append((a,b,t)))
    monkeypatch.setattr(compiler, "g_snd", lambda *_: None)
    compiler.g_counter(ctx, SimpleNamespace(id="clock"), {"_gid":"clock.counter","from":37,
                       "to":37,"fmt":"00:37"}, 0)
    assert out[0][2] == "00:00"
    assert out[-1][2] == "00:37"
    assert out[-1][1] - out[-1][0] >= ctx.fps
    assert all(before[1] == after[0] for before, after in zip(out, out[1:]))


def test_measured_accents_at_zero_and_the_negative_control(tmp_path):
    import subprocess
    import sound_library
    from first_film_sound import rendered_accents, delivery_music_windows
    sid = "impact_9"
    ref = sound_library.path(sid)
    cue = {"at":0., "gain_db":0., "offset_s":.11, "storage_key":sound_library.asset_key(1,sid)}
    delivered, silence = (str(tmp_path/f"{name}.m4a") for name in ("hit","silence"))
    subprocess.run(["ffmpeg","-v","error","-ss","0.11",
                    "-i",ref,"-t","0.75","-c:a","aac",delivered], check=True)
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","anullsrc","-t","0.75",silence], check=True)
    assert rendered_accents(delivered, [cue])[0]["at"] == pytest.approx(sound_library.hit_at(cue))
    assert rendered_accents(silence, [cue]) == []
    track = {"storage_key":"song", "start":0.,"end":.75,"gain_db":6.}
    music = delivery_music_windows([(1,track,.75)],[(2,cue,None)],{"song":delivered,cue["storage_key"]:ref})
    assert music[0][1]["_cue_windows"][0][1] >= 6.


def test_thai_tokens_and_measured_title_facts():
    from script_words import join_tokens
    from reply_truth import first_cut_summary
    assert join_tokens(["การ", "บันทึก", "OBS", "Studio"]) == "การบันทึก OBS Studio"
    rows = [dict(group="tx.b01.big", start=0,end=1,text=t) for t in ("TAKE A SEAT","the hard way")]
    rows.append(dict(group="tx.b02.counter",start=1,end=2,text="1647"))
    reply = first_cut_summary({"duration_s":7.2,"picture_qc":{"visible_title_moments":rows},
            "craft_report":{"audible_accents":[{"role":"impact","at":0.03}]}},12.84)
    assert "TAKE A SEAT / the hard way" in reply and "13 seconds" in reply
    assert "0.03 seconds" in reply and "1647" not in reply


def test_adjacent_opaque_sources_cover_every_frame_through_fractional_cut(tmp_path):
    import subprocess
    import renderer
    fps = 30000/1001
    paths = {}
    for name, color in (("base","black"), ("outgoing","red"), ("incoming","blue")):
        paths[name] = str(tmp_path / f"{name}.mp4")
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                        f"color={color}:s=160x90:r=30000/1001:d=1.5","-an","-threads","1",
                        "-c:v","libx264",paths[name]],check=True)
    edl = dict(keep=[[0.,1.5]], frame=dict(ratio="9:16",mode="crop"), overlays=[
        dict(id="first",asset_key="outgoing",kind="video",fit="source_blur",start=0.,duration_s=19/fps),
        dict(id="next",asset_key="incoming",kind="video",fit="cover",start=19/fps,duration_s=1.5-19/fps)])
    out = str(tmp_path / "film.mp4")
    renderer.render_edl(edl, {"words":[],"video":{"duration":1.5}}, paths["base"], out,
                        str(tmp_path), True, suppress_outro=True, asset_locals=paths)
    raw = subprocess.check_output(["ffmpeg","-v","error","-i",out,"-vf","scale=4:4",
                                   "-pix_fmt","rgb24","-f","rawvideo","-"])
    rgb = np.frombuffer(raw,np.uint8).reshape(-1,4,4,3).mean(axis=(1,2))
    assert rgb[:19,0].min() > 200 and rgb[19:,2].min() > 200


def test_bed_claim_matches_music_in_two_separate_passages(tmp_path):
    import subprocess
    from first_film_sound import rendered_bed
    track = dict(start=0., end=2., offset_s=0.)
    paths = []
    for i in (16,42):
        path = str(tmp_path/f"recording-{i}.wav")
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                        f"anoisesrc=color=pink:seed={i}:duration=2",path],check=True)
        paths.append(path)
    assert rendered_bed(paths[0], track, paths[0], 2)
    assert not rendered_bed(paths[0], track, paths[1], 2)


def test_two_salient_subjects_leave_the_empty_centre_out_of_a_single_subject_crop():
    from score.perceive import salient_framing
    gray = np.zeros((90,160), np.uint8)
    gray[26:61,10:36] = 200
    gray[23:58,124:151] = 200
    framing = salient_framing(gray)
    assert abs(framing["focus"][0] - .5) > .15
    boxes = framing["salient_regions"]
    assert min(b[0] for b in boxes) < .25 and max(b[2] for b in boxes) > .75


def test_chapter_reading_time_scales_with_copy_and_keeps_one_centre(monkeypatch):
    out = []
    monkeypatch.setattr(compiler, "span_of", lambda *_: (0, 14))
    monkeypatch.setattr(compiler, "display", lambda ctx,i,t,a,z,opt,b: out.append((z,opt["seat"])))
    monkeypatch.setattr(compiler, "g_snd", lambda *_: None)
    ctx = SimpleNamespace(index={"first_film":True}, fps=30, dur_f=90, governed=True)
    for label in ("{n} SCOUT", "{n} REBUILD THE WEST WALL"):
        compiler.g_counter(ctx, SimpleNamespace(id="game"), {"_gid":"game.counter",
            "chapter":True,"fmt":label,"from":1,"to":1,"seat":[.32,.5]}, 0)
    assert out[1][0] > out[0][0] > 30 and out[1][1][0] == out[0][1][0] == .5


def test_reading_push_keeps_both_ends_of_the_line_on_every_frame():
    target = [.36,-.16,.78,1.16]
    path = source_guard.reading_move(target,.42/1.32,36,30)
    assert path[0][2]-path[0][0] > path[-1][2]-path[-1][0]
    assert all(c[0] <= .36+1e-6 and c[2] >= .78-1e-6 for c in path)
    assert np.allclose(path[-1],target) and path[16] == path[-1]


def test_reading_crop_keeps_a_subject_absent_from_the_storyboard_still():
    l1 = {"frame": [1080, 1920], "fps": 30, "items": [
        {"id": "demo", "k": "shot", "pic": "main", "src": [0, 2], "f": [0, 60]}]}
    index = {"_first_film_source_guard": True, "video": {"width": 1920, "height": 1080, "duration": 2},
             "spatial": {"samples": [{"t": 1.2, "faces": [[.02, .24, .25, .55]]}]},
             "visual_storyboard": {"evidence": [{"representative_t": .5, "visible_text": "Building",
                                                 "text_geometry": [[.45, .77, .85, .83]]}]}}
    source_guard.apply(l1, index, {})
    left, top, right, bottom = l1["items"][0]["crop"]
    assert left <= .02 and top <= .24 and right >= .85 and bottom >= .83


def test_counter_stays_visible_across_a_nearby_picture_cut(monkeypatch):
    from score import lower
    def item(l1, word, start, end, report):
        return {"id": "tx." + word["id"], "start": start / 30, "end": end / 30}
    monkeypatch.setattr(lower, "text_item", item)
    monkeypatch.setattr(lower, "no_double_type", lambda out, report: out)
    words = [{"k": "word", "role": "big", "id": f"b01.counter.{i}.0", "t": t,
              "x": .4, "y": .4, "f": span}
             for i, (t, span) in enumerate([("12", [0, 24]), ("16", [24, 70])])]
    panels = lower.lower_texts({"fps": 30, "items": words, "dur_f": 70}, {},
                              [({"f": [a, b]}, a, b, 1) for a, b in ((0, 22), (22, 69), (69, 70))])
    assert panels[0]["end"] == panels[1]["start"] == 24/30
    assert panels[1]["end"] == 70/30


def test_reply_knows_the_reframe_from_the_actual_player_size():
    from reply_truth import first_cut_summary
    player = {"width": 720, "height": 1280, "duration_s": 7}
    assert "landscape footage" in first_cut_summary(player, 13, {"width": 1920, "height": 1080})
    assert "landscape footage" not in first_cut_summary(player, 13, {"width": 1080, "height": 1920})

def test_cutaways_own_first_frame_at_each_centisecond_join(tmp_path):
    import subprocess
    import renderer
    files = {}
    for color in ("black","red","blue"):
        f = tmp_path / (color + ".mp4")
        subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i",
                        f"color={color}:s=160x90:r=60:d=5","-c:v","libx264",
                        "-threads","1",str(f)],check=True)
        files[color] = str(f)
    starts = [.5,1.47,2.67,3.7,4.17,5.]
    overlays = [dict(id=f"o{i}",asset_key=("red","blue")[i%2],kind="video",
                     fit=("cover","source_blur")[i%2],start=a,duration_s=round(b-a,2))
                for i,(a,b) in enumerate(zip(starts,starts[1:]))]
    e = dict(keep=[[0.,1.53],[1.7,3.23],[3.4,4.31]],frame=dict(ratio="9:16",mode="crop"),
             inserts=[dict(id="lead",asset_key="black",kind="video",at_output_s=0.,duration_s=1.03)],
             overlays=overlays)
    out=str(tmp_path/"mix.mp4")
    renderer.render_edl(e,{"video":{"duration":5}},files["black"],out,str(tmp_path),True,
                        asset_locals=files,suppress_outro=True,discard_audio=True)
    raw=subprocess.check_output(["ffmpeg","-v","error","-i",out,"-vf","scale=4:4",
                                 "-pix_fmt","rgb24","-f","rawvideo","-"])
    rgb=np.frombuffer(raw,np.uint8).reshape(-1,4,4,3).mean(axis=(1,2))
    for i,(a,b) in enumerate(zip(starts,starts[1:])):
        color=(0,2)[i%2]
        assert rgb[renderer.first_frame_at(a,30):renderer.first_frame_at(b,30),color].min()>200


def test_native_frame_time_replaces_coarse_shot_boundary(tmp_path):
    import subprocess
    from score import picture_cuts
    f=tmp_path/"source.mp4"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                    "color=red:s=120x80:r=60:d=1","-vf",
                    "drawbox=color=blue:t=fill:enable='gte(n,31)'",
                    "-c:v","libx264","-threads","1",str(f)], check=True)
    rec=picture_cuts.native_cut_times(f,{"cuts":[.5],"fps":15})
    shot={"pic":"main","src":[.5,.9]}
    picture_cuts.align_source_spans({"items":[shot]},rec)
    assert abs(shot["src"][0]-31/60)<.001
    assert shot["src"][1]==.9


def test_music_receipt_uses_one_sample_clock_for_aac_passages(monkeypatch):
    import numpy as np
    from score import sound
    from first_film_sound import rendered_bed
    rng = np.random.default_rng(1148)
    rate = sound.AR
    bed = rng.normal(0,.03,(8*rate,1)).astype(np.float32)
    voice = rng.normal(0,.10,bed.shape).astype(np.float32)
    reads = []
    def pcm(path, rate, ch, t0=None, dur=None):
        reads.append((path,t0))
        assert not t0
        return (bed + voice if path=="player" else bed)[:round(dur*rate)]
    monkeypatch.setattr(sound,"pcm",pcm)
    assert rendered_bed("player",{"start":0.,"end":8.},"track",8.)
    assert len(reads)==2


def test_pieces_of_a_speakers_shot_hold_the_same_full_bleed_face_crop():
    from score.source_guard import face_path
    faces=[{"t":1., "face":[.42,.15,.58,.55]},
           {"t":1.4,"person":[.24,.10,.78,.97]},
           {"t":2.,"face":[.46,.18,.61,.56]}]
    path=face_path(faces,0.,3.,.32)
    assert path(1.39)==path(1.4)==path(1.9)
    left,top,right,bottom=path(1.4)
    assert top==0. and bottom==1. and left<=.42 and right>=.61


def test_library_tick_gets_music_space_on_its_played_transient(tmp_path):
    import numpy as np, subprocess
    import first_film_sound, sound_library
    bed=tmp_path/"bed.wav"
    rate=12000
    wave=.15*np.sin(2*np.pi*440*np.arange(rate*2)/rate)
    subprocess.run(["ffmpeg","-v","error","-f","f32le","-ar",str(rate),"-ac","1","-i","pipe:0",str(bed)],
                   input=wave.astype(np.float32).tobytes(),check=True)
    row=sound_library.get("click_8")
    key=f"sfx/1/lib-click_8-{row['sha'][:10]}.flac"
    cue={"at":1.,"storage_key":key,"gain_db":0.}
    song={"start":0.,"end":2.,"storage_key":"song","gain_db":0.}
    tracks=first_film_sound.delivery_music_windows([(1,song,2.)],[(2,cue,None)],
                                                    {key:sound_library.path("click_8"),"song":str(bed)})
    [(at,depth)]=tracks[0][1]["_cue_windows"]
    assert 1.<=at<1.05 and depth>=6.


def test_quiet_song_is_identified_across_independent_passages_under_voice(monkeypatch):
    import numpy as np
    from score import sound
    from first_film_sound import rendered_bed
    rng=np.random.default_rng(3819)
    shape=(16*sound.AR,1)
    song=rng.normal(0,.012,shape).astype(np.float32)
    other=rng.normal(0,.012,shape).astype(np.float32)
    voice=rng.normal(0,.225,shape).astype(np.float32)
    files={"song":song,"other":other,"player":song+voice}
    monkeypatch.setattr(sound,"pcm",lambda path,rate,ch,dur=None:files[path][:round(dur*rate)])
    track={"start":0.,"end":16.}
    assert rendered_bed("player",track,"song",16.)
    assert not rendered_bed("player",track,"other",16.)


def test_overlay_animated_scale_keeps_its_clock_in_cropped_proof():
    from schemas import anim_value, clip_anim
    from stitch import window_edl
    from timeline import Timeline

    curve = [{"t": 0, "v": .5}, {"t": .267, "v": .7}, {"t": .6, "v": .9}]
    assert clip_anim(curve, .267) == curve[:2]
    edl = {"keep": [[0, 3]], "overlays": [{"id": "card", "start": .4,
            "duration_s": .6, "scale": curve}]}
    part = window_edl(edl, Timeline(edl["keep"]), .5, .867, keep_audio=True)
    scale = part["overlays"][0]["scale"]
    assert anim_value(scale, 0) == pytest.approx(anim_value(curve, .1), abs=.001)
    assert anim_value(scale, .367) == pytest.approx(anim_value(curve, .467), abs=.001)
    assert all(a["t"] < b["t"] for a, b in zip(scale, scale[1:]))


def test_short_pictures_on_either_side_of_a_spoken_cut_keep_their_own_camera():
    from score.lower import shot_runs

    parts = [(180, 203), (203, 205), (205, 207), (207, 290)]
    shots = [{"id": str(a), "f": [a, b]} for a, b in parts]
    runs = shot_runs(shots, 6, {205})
    assert [(item["id"], start, end) for item, start, end, _ in runs] == [
        ("180", 180, 205), ("207", 205, 290)]


def test_landscape_slide_rebuild_uses_its_own_video_and_editable_print(tmp_path):
    from score import lower, source_slides

    row = {"evidence_id": "slide", "representative_t": 21.5,
           "visible_text": "Critical thinking. | Practical solutions."}
    layout = {"id": "slide", "picture": [.58, .11, .90, .74], "paper": "#102030"}
    ctx = SimpleNamespace(index={"visual_storyboard": {"evidence": [row]},
                                 "first_film_slides": [layout]}, voices={}, dna={})
    shot = {"k": "shot", "id": "factory", "f": [0, 90], "src": [20, 23.2],
            "pic": "main", "crop": [0, -1, 1, 2], "slide_evidence": "slide"}
    film = {"fps": 30, "dur_f": 90, "frame": [1080, 1920], "items": [shot],
            "voices": {"a": {"font": "Anton-Regular.ttf", "px": 80}},
            "assets": {"main": {"path": "source.mp4", "kind": "video", "w": 1920, "h": 1080}}}
    assert source_slides.compose(ctx, film)[0]["evidence_id"] == "slide"
    assert shot["pic"] == "plate" and shot["plate"]["c0"] == layout["paper"]
    photo, = lower.lower_cards(film, str(tmp_path), lower.Bake(str(tmp_path)), {})
    assert photo["source_crop"] == layout["picture"] and photo["asset_key"] == "main"
    assert photo["source_start_s"] == 20 and photo["rate"] == pytest.approx(3.2 / 3.)
    text = lower.lower_texts(film, {})
    assert [item["text"] for item in text] == ["Critical thinking.", "Practical solutions."]
    assert all(item["start"] == 0 and item["end"] == 3 for item in text)


def test_zoom_anchor_projects_the_measured_offcentre_reading_column():
    from score.lower import zoom_of

    box = [.3815, .2915, .7985, .7085]
    z = zoom_of({"crop": box}, 0, 30, 30, "column")
    point = z["path"][0]
    travel = 1 - 1/(1 + point["s"])
    assert travel * point["cx"] == pytest.approx(box[0], abs=1e-4)
    assert travel * point["cy"] == pytest.approx(box[1], abs=1e-4)


def test_spoken_edge_repair_remaps_both_ends_of_the_picture_and_camera():
    from timeline import Timeline, remap_program_items

    before = [[0., 2.], [3., 8.]]
    after = [[0., 2.02], [3., 8.]]
    zoom = {"id": "z.take", "mode": "path", "start": 1., "end": 3.,
            "path": [{"f": 0., "cx": .5, "cy": .5, "s": 1.},
                     {"f": 1., "cx": .6, "cy": .5, "s": 1.}]}
    picture = {"id": "ov.take", "fit": "source_blur", "start": 1.,
               "duration_s": 2., "kind": "video", "asset_key": "original", "source_start_s": 10.}
    edl = {"keep": after, "effects": {"zooms": [zoom]}, "overlays": [picture]}
    remap_program_items(edl, Timeline(before), Timeline(after))
    attached, = edl["overlays"]
    cam, = edl["effects"]["zooms"]
    assert cam["end"] == pytest.approx(3.02)
    assert attached["start"] == cam["start"]
    assert attached["start"] + attached["duration_s"] == pytest.approx(cam["end"])
    assert attached["duration_s"] * attached["rate"] == pytest.approx(2.)


def test_native_slide_photo_is_bounded_by_its_real_border_and_paper_colour():
    from score.source_slides import photo_layout
    import cv2

    rng = np.random.default_rng(13)
    image = np.full((360, 640, 3), [18, 26, 5], dtype=np.uint8)
    image[40:255, 374:580] = rng.integers(0, 255, (215, 206, 3), dtype=np.uint8)
    cv2.rectangle(image, (372, 38), (582, 257), (175, 197, 189), 2)
    cv2.putText(image, "Engineering", (12, 120), cv2.FONT_HERSHEY_SIMPLEX, .8, (230,230,230), 2)
    design = photo_layout(image)
    assert design["picture"] == pytest.approx([372/640, 38/360, 582/640, 257/360], abs=.02)
    assert design["paper"] == "#051A12"
    assert photo_layout(rng.integers(0, 255, image.shape, dtype=np.uint8)) is None
