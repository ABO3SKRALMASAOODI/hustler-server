import copy
import json
import pytest

import source_screen
from score import source_guard


def test_both_editor_fallbacks_start_from_the_persisted_cleared_upload():
    from types import SimpleNamespace
    rows = [{"version": 1, "json": {"keep": [[0., 14.17]], "texts": []}}]
    evidence = {"status": "verified", "version": 1, "safe_end_s": 10.1,
                "source_duration_s": 14.167, "source_sha256": "sha"}
    def save(edl, note):
        rows.append({"version": 2, "json": edl})
        return "saved"
    ctx = SimpleNamespace(duration=10.1, index={"source_screen": evidence},
                          latest_edl=lambda: rows[-1], apply_score=save)
    start = source_screen.clear_start_state(ctx)
    assert start["version"] == 2 and start["json"]["keep"] == [[0., 10.1]]
    assert rows[0]["json"]["keep"] == [[0., 14.17]]
    source_screen.check_render(start["json"], evidence, "original", "sha")
    source_screen.clear_start_state(ctx)
    assert len(rows) == 2


@pytest.mark.parametrize("speed", [[], [{"id": "sp1", "start": 50., "end": 100., "factor": 2.}]])
def test_clips_spliced_after_the_first_video_follow_its_cleared_end(speed):
    """Ticket #3443 (job 146594): 12 uploads, the first one 197.163 s with its picture ending at
    197.14 s. The 11 others stayed at 197.16 s, the save was invalid and the first film failed."""
    from types import SimpleNamespace
    from schemas import validate_edl
    from timeline import keep_boundaries
    lengths = [133.27, 99.69, 40.64, 93.08, 138.5, 121., 70.04, 141.18, 93.87, 119.68, 63.49]
    full = [[0., 197.16]]
    start = validate_edl({"keep": full, "speed": speed, "inserts": [
        {"id": f"ins{i}", "kind": "video", "asset_key": f"clips/{i}.mp4", "duration_s": d,
         "at_output_s": keep_boundaries(full, speed)[-1]}
        for i, d in enumerate(lengths, 1)]}, 197.163).model_dump()
    rows = [{"version": 2, "json": start}]
    evidence = {"status": "verified", "version": 1, "safe_end_s": 197.14,
                "source_duration_s": 197.163, "source_sha256": "sha"}
    def save(edl, note):
        rows.append({"version": 3, "json": validate_edl(edl, 197.14).model_dump()})
        return "saved"
    ctx = SimpleNamespace(duration=197.14, index={"source_screen": evidence},
                          latest_edl=lambda: rows[-1], apply_score=save)
    saved = source_screen.clear_start_state(ctx)["json"]
    assert saved["keep"] == [[0., 197.14]]
    assert [(i["id"], i["duration_s"]) for i in saved["inserts"]] == [
        (f"ins{i}", d) for i, d in enumerate(lengths, 1)]
    assert {i["at_output_s"] for i in saved["inserts"]} == {keep_boundaries(saved["keep"], speed)[-1]}
    assert start["inserts"][0]["at_output_s"] == keep_boundaries(full, speed)[-1]
    source_screen.check_render(saved, evidence, "original", "sha")


def test_failed_clearance_write_cannot_continue_to_the_unbounded_fallback():
    from types import SimpleNamespace
    ctx = SimpleNamespace(duration=10.1, index={"source_screen": {}},
        latest_edl=lambda: {"json": {"keep": [[0., 14.17]]}},
        apply_score=lambda *a: "REJECTED")
    with pytest.raises(ValueError, match="not saved"):
        source_screen.clear_start_state(ctx)


def test_screen_samples_accept_the_live_scene_detector_shot_type():
    from schemas import Shot
    typed = [Shot(id=1, start=0., end=10.17), Shot(id=2, start=10.17, end=14.17)]
    times = source_screen.sample_times(14.167, 30., typed)
    assert times == source_screen.sample_times(14.167, 30., [s.model_dump() for s in typed])
    assert any(9.9 <= t < 10.1 for t in times) and all(0 <= t < 14.167 for t in times)


def test_final_frame_seek_cannot_round_past_the_last_decodable_frame():
    times = source_screen.sample_times(35.4, 30, [{"start": 0, "end": 35.4}])
    assert times[-1] == 35.366
    assert float(f"{times[-1]:.3f}") <= 1061 / 30


@pytest.mark.parametrize("duration,source_fps,picture_end,proxy_fps", [
    (45.720, 120., 45.700, 30.), (83.243, 30., 83.200, 30.),
])
def test_source_screen_reads_proxy_frames_and_never_clears_unseen_audio_tail(
        monkeypatch, tmp_path, duration, source_fps, picture_end, proxy_fps):
    from PIL import Image
    from score import boards
    seen = []
    last = (round(picture_end * proxy_fps) - 1) / proxy_fps
    def grab(src, t, **kw):
        seen.append(t)
        return Image.new("RGB", (40, 60)) if t <= last else None
    monkeypatch.setattr(boards, "grab", grab)
    monkeypatch.setattr(source_screen.llm, "ask_vision", lambda *a, **kw:
        '{"reviewed_all_frames":true,"branding_screen_present":false}')
    result = source_screen.build("proxy.mp4", duration, source_fps,
        [{"start": 0, "end": duration}], "sha", str(tmp_path),
        video_info={"duration": duration, "video_duration": picture_end, "fps": proxy_fps})
    assert last - .002 <= seen[-1] <= last
    assert result["safe_end_s"] == picture_end
    assert result["source_duration_s"] == duration
    with pytest.raises(ValueError, match="cleared source boundary"):
        source_screen.check_render({"keep": [[0, duration]]}, result, "original", "sha")
def test_screen_review_includes_the_final_picture_on_a_short_track(tmp_path, monkeypatch):
    from PIL import Image
    from score import boards
    seen = []
    def grab(_path, t, **_):
        seen.append(t)
        return Image.new("RGB", (160, 90), "red") if t <= .08 else None
    monkeypatch.setattr(boards, "grab", grab)
    monkeypatch.setattr(source_screen.llm, "ask_vision", lambda *a, **k:
        '{"reviewed_all_frames":true,"branding_screen_present":false}')
    result = source_screen.build("source.mp4", .2, 25, [], "sha", str(tmp_path),
        video_info={"duration": .2, "video_duration": .12, "fps": 25})
    assert max(seen) == .08
    assert result["safe_end_s"] == .12
    assert result["source_duration_s"] == .2


def test_real_picture_tail_is_reviewed_when_audio_runs_longer(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from score import boards
    ffmpeg = shutil.which(boards.FFMPEG)
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")
    path = tmp_path / "longer-audio.mp4"
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "color=c=blue:s=160x90:r=25:d=0.12", "-f", "lavfi", "-i",
        "anullsrc=r=48000:cl=mono:d=0.2", "-vf",
        "drawbox=color=red:t=fill:enable='gte(t,0.08)'", "-c:v", "libx264",
        "-threads", "1", "-filter_threads", "1", "-c:a", "aac", str(path)],
        check=True, capture_output=True, timeout=20)
    grab, frames = boards.grab, []
    def observe(*a, **k):
        im = grab(*a, **k)
        frames.append(im)
        return im
    monkeypatch.setattr(boards, "grab", observe)
    monkeypatch.setattr(source_screen.llm, "ask_vision", lambda *a, **k:
        '{"reviewed_all_frames":true,"branding_screen_present":false}')
    import media
    result = source_screen.build(str(path), .2, 25, [], "sha", str(tmp_path),
                                 video_info=media.probe(str(path)))
    assert all(im is not None for im in frames)
    red, _green, blue = frames[-1].getpixel((80, 45))
    assert red > 200 and blue < 50  # the final picture, not an earlier substitute
    assert result["safe_end_s"] == .12
    assert result["source_duration_s"] == .2


def test_semantic_tail_cut_stops_at_last_clear_frame_not_detected_shot_edge():
    verdict = {"reviewed_all_frames": True, "branding_screen_present": True,
               "last_content_frame_id": 1, "first_branding_frame_id": 2}
    result = source_screen.interpret(json.dumps(verdict), [0, 9.9, 10.1, 14], 14.2, 30)
    assert result["safe_end_s"] == 9.9
    assert result["safe_end_s"] < 10.1


@pytest.mark.parametrize("answer", [{}, {"reviewed_all_frames": False},
    {"reviewed_all_frames": True, "branding_screen_present": True,
     "last_content_frame_id": 3, "first_branding_frame_id": 2}])
def test_incomplete_screen_evidence_never_admits_first_film(answer):
    with pytest.raises(ValueError):
        source_screen.interpret(json.dumps(answer), [0, 8, 10, 14], 14.2, 30)


def test_private_view_does_not_edit_original_index_and_render_blocks_fallback_tail():
    evidence = {"status": "verified", "version": 1, "safe_end_s": 9.9, "source_sha256": "sha"}
    index = {"video": {"duration": 14.2}, "source_screen": evidence,
             "shots": [{"start": 0, "end": 10.1}, {"start": 10.1, "end": 14.2}]}
    before = copy.deepcopy(index)
    bounded = source_screen.first_film_index(index)
    assert index == before and bounded["video"]["duration"] == 9.9
    assert bounded["shots"] == [{"start": 0, "end": 9.9}]
    source_screen.check_render({"keep": [[0, 9.9]]}, evidence, "original", "sha")
    with pytest.raises(ValueError):
        source_screen.check_render({"keep": [[0, 10.1]]}, evidence, "original", "sha")
    with pytest.raises(ValueError):
        source_screen.check_render({"overlays": [{"asset_key": "original",
            "source_start_s": 9.5, "duration_s": .5}]}, evidence, "original", "sha")


@pytest.mark.parametrize("rate,duration,admitted", [
    (None, .4, True), (1., .4, True), (.5, .8, True), (2., .4, False),
])
@pytest.mark.parametrize("bucket", ["inserts", "overlays"])
def test_source_picture_clearance_uses_consumed_source_clock(bucket, rate, duration, admitted):
    evidence = {"status": "verified", "version": 1, "safe_end_s": 9.9,
                "source_sha256": "sha"}
    edl = {bucket: [{"asset_key": "original", "kind": "video",
                     "source_start_s": 9.5, "duration_s": duration, "rate": rate}]}
    # duration_s is output time in both buckets. The renderer consumes duration*rate
    # of source: speeding up must not admit the unverified tail, while a slow
    # insert may occupy more output time using only the cleared source window.
    if admitted:
        source_screen.check_render(edl, evidence, "original", "sha")
    else:
        with pytest.raises(ValueError, match="cleared source boundary"):
            source_screen.check_render(edl, evidence, "original", "sha")


def _scene():
    return ({"frame": [720, 1280], "items": [{"id": "quay", "pic": "main",
             "src": [6.6, 8.], "crop": [.15, 0, .65, 1]}]},
            {"_first_film_source_guard": True, "video": {"width": 1920,
             "height": 1080, "duration": 20}, "spatial": {"samples": [{"t": 7., "focus": [.65, .5]}, {"t": 9., "focus": [.65, .5]}]}, "shots": [{"start": 0, "end": 6.52},
             {"start": 6.52, "end": 12.85}]})


def test_frame_clearance_rounds_inward_to_the_edl_clock():
    index = {"video": {"duration": 14.2}, "source_screen": {
        "status": "verified", "version": 1, "safe_end_s": 9.866667}}
    assert source_screen.first_film_index(index)["video"]["duration"] == 9.86


def test_full_source_clearance_preserves_a_last_word_at_fractional_eof():
    index = {"video": {"duration": 3.582}, "words": [{"w": "end", "t0": 3, "t1": 3.582}],
             "source_screen": {"status": "verified", "version": 1,
                               "safe_end_s": 3.582, "source_duration_s": 3.582}}
    bounded = source_screen.first_film_index(index)
    assert bounded["words"] == index["words"] and bounded["video"]["duration"] == 3.582


def test_neighbouring_shot_face_does_not_authorize_quay_crop():
    film, index = _scene()
    rows = source_guard.apply(film, index, {"samples": [{"t": 6.5, "face": [.3, .2, .5, .4]}]})
    c = film["items"][0]["crop"]
    assert 0 <= c[0] < c[2] <= 1 and c[1] == 0 and c[3] == 1
    assert (c[0]+c[2])/2 == pytest.approx(.65)
    assert rows[0]["reason"] == "local_saliency_crop"


def test_first_film_fallback_reframer_requests_local_crop(monkeypatch):
    import agent_tools
    from types import SimpleNamespace
    _, index = _scene()
    ctx = SimpleNamespace(index=index, duration=20)
    monkeypatch.setattr(agent_tools, "_layout_reframe", lambda ctx, ratio, mode: (ratio, mode))
    assert agent_tools._auto_reframe(ctx) == ("9:16", "crop")


def test_subject_fully_outside_crop_still_counts_and_all_camera_frames_are_safe():
    film, index = _scene()
    film["items"][0]["crop"] = [[.15, 0, .65, 1], [.2, 0, .7, 1]]
    rows = source_guard.apply(film, index, {"samples": [{"t": t, "person": [.8, .1, .95, .9]} for t in (7., 7.5)]})
    assert all(0 <= c[0] <= .8 and .95 <= c[2] <= 1 for c in film["items"][0]["crop"])
    assert rows[0]["reason"] == "local_subject_crop"


def test_existing_edits_outside_first_film_unchanged():
    film, index = _scene()
    del index["_first_film_source_guard"]
    before = copy.deepcopy(film)
    assert source_guard.apply(film, index, {}) == [] and film == before


def test_source_crop_does_not_create_a_black_backing(tmp_path):
    from score import lower
    from types import SimpleNamespace
    film, index = _scene()
    film.update(fps=30, spine=[], assets={"main": {"kind": "video", "path": "source.mp4", "w": 1920, "h": 1080}})
    film["items"][0].update(k="shot", f=[0, 42])
    source_guard.apply(film, index, {})
    bake = SimpleNamespace(locals={}, plate=lambda *a: "backing.png")
    overlays, *_ = lower.lower_pictures(film, str(tmp_path), bake, {})
    assert all(o["asset_key"] != "backing.png" for o in overlays)
    assert not film["items"][0].get("source_full_frame")


def _static_text_perception():
    return {"shots": [{"t": [0., 20.], "change": 0., "faces_seen": 0.}],
            "text": [{"t": [0., 20.], "box": [.1, .2, .9, .4], "seen": 12}],
            "palette": [{"hex": "#E8E2C9", "share": .8}]}


def test_static_slide_text_survives_source_guard_and_portrait_lowering():
    from score import lower
    film, index = _scene()
    film.update(fps=30, spine=[{"f": [0, 42], "src": [6.6, 8.]}],
                assets={"main": {"kind": "video", "path": "source.mp4",
                                  "w": 1920, "h": 1080}})
    film["items"][0].update(k="shot", f=[0, 42])
    result = source_guard.apply(film, index, _static_text_perception())
    assert result[0]["reason"] == "static_source_text_fit"
    window, frame = lower.base_window(film)
    assert frame["ratio"] == "9:16" and frame["mode"] == "pad_blur"
    assert window == pytest.approx(film["items"][0]["crop"])
    assert window[0] <= .1 and window[2] >= .9


def test_legacy_first_cut_preserves_the_same_measured_static_text(monkeypatch):
    import agent_tools
    from types import SimpleNamespace
    _, index = _scene()
    index["director_preparation"] = {"version": 1, "perception": _static_text_perception()}
    monkeypatch.setattr(agent_tools, "set_frame", lambda ctx, ratio, mode: (ratio, mode))
    assert agent_tools._auto_reframe(SimpleNamespace(index=index)) == ("9:16", "pad_blur")


@pytest.mark.parametrize("change,faces", [(0., None), (.18, None), (0., .5), (.18, .5)])
def test_missing_face_reading_or_a_live_subject_does_not_trigger_slide_fit(change, faces):
    film, index = _scene()
    per = _static_text_perception()
    per["shots"][0].update(change=change, faces_seen=faces)
    assert source_guard.apply(film, index, per)[0]["reason"] != "static_source_text_fit"
    assert not film["items"][0].get("source_full_frame")


def test_off_spine_static_slide_uses_its_own_blurred_picture(tmp_path):
    from score import lower
    from types import SimpleNamespace
    film, index = _scene()
    film.update(fps=30, spine=[], assets={"main": {"kind": "video",
                "path": "source.mp4", "w": 1920, "h": 1080}})
    film["items"][0].update(k="shot", f=[0, 42])
    source_guard.apply(film, index, _static_text_perception())
    plates = []
    def plate(style, *size):
        plates.append(style)
        return "backing.png"
    overlays, *_ = lower.lower_pictures(film, str(tmp_path),
                                      SimpleNamespace(locals={}, plate=plate), {})
    main = next(o for o in overlays if o["asset_key"] == "main")
    assert not main.get("source_crop") and main["fit"] == "source_blur"
    assert len(overlays) == 1 and not plates


def test_fractional_eof_spine_rounding_matches_the_publication_gate():
    film, index = _scene()
    index["video"]["duration"] = 10.026
    index["source_screen"] = {"status": "verified", "source_duration_s": 10.026}
    # The 30 fps spine rounds the fully cleared source's end to 10.0333.
    film["items"][0]["src"] = [8., 10.033333]
    assert source_guard.apply(film, index, {})
    # The identical end is forbidden if this is a boundary BEFORE an outro.
    index["source_screen"]["source_duration_s"] = 14.
    with pytest.raises(ValueError, match="outside cleared"):
        source_guard.apply(film, index, {})


def test_perception_cannot_relabel_a_neighbouring_shots_face_as_local():
    from score.perceive import face_at
    rows = [{"t": 6.5, "faces": [[.2, .1, .5, .4]]}]
    shots = [{"start": 0, "end": 6.52}, {"start": 6.52, "end": 12.85}]
    assert face_at(rows, 6.6, shots) is None
    assert face_at(rows, 6.4, shots) == rows[0]["faces"][0]
    # No inferred shot outside the known intervals; legacy non-first edits
    # retain their existing nearest-sample behavior.
    assert face_at(rows, 6.6, []) is None
    assert face_at(rows, 6.6) == rows[0]["faces"][0]


def test_source_review_does_not_seek_into_the_audio_only_tail(monkeypatch, tmp_path):
    # Actual p5533: audio/container24.803333,743 video frames at30fps.
    import media
    from PIL import Image
    from score import boards
    monkeypatch.setattr(media, 'probe', lambda _: {'duration': 24.803,
        'video_duration': 24.767, 'fps': 30.})
    sampled = []
    def grab(path, t, **kwargs):
        sampled.append(t)
        return Image.new('RGB', (40, 60)) if t <= 742 / 30 else None
    monkeypatch.setattr(boards, 'grab', grab)
    monkeypatch.setattr(source_screen.llm, 'ask_vision', lambda *a, **k:
        '{"reviewed_all_frames":true,"branding_screen_present":false}')
    result = source_screen.build('proxy.mp4', 24.803, 30., [], 'sha', str(tmp_path))
    assert max(sampled) == 24.733
    # Screening certifies only the inspected picture interval. Preserve the
    # full source/audio clock separately; normal word-edge checks govern cuts.
    assert result['safe_end_s'] == 24.767
    assert result['sample_video_duration_s'] == 24.767
    assert result['source_duration_s'] == 24.803


def test_the_source_screen_review_keeps_a_pieces_own_credits():
    """18 Nov 2026, p5717 (egf-fixes-1118d): a music video's closing director credit, under the song's
    last 2.3 s, was read as an end slate and cut from the first film with the song's ending. The
    review now reads the piece's own credits as content; only app, platform or channel screens are
    flagged."""
    import inspect
    import source_screen
    src = inspect.getsource(source_screen.build)
    assert "belongs" in src
    assert "is content, not branding" in src


def test_a_speaker_leaving_the_set_ends_the_first_film_on_his_last_word_before_it():
    """p6338: the empty backdrop after the farewell (with an English clip under it) played in the first film."""
    import json
    import source_screen
    times = [0.0, 156.56, 158.56, 160.56, 162.56, 164.56, 166.56, 168.52]
    answer = json.dumps({"reviewed_all_frames": True, "branding_screen_present": True, "last_content_frame_id": 4,
                         "first_branding_frame_id": 5, "end_kind": "departure", "reason": "the speaker exits"})
    ev = source_screen.interpret(answer, times, 168.56, 25.0)
    assert ev["safe_end_s"] == 162.56 and ev["departure_s"] == 164.56
    words = [{"w": "ขอบคุณ", "t0": 163.18, "t1": 163.6}, {"w": "ครับ", "t0": 163.86, "t1": 164.1},
             {"w": "fuck", "t0": 166.17, "t1": 166.55}]
    index = {"source_screen": ev, "video": {"duration": 168.56}, "shots": [{"start": 0, "end": 168.56}],
             "words": words, "sentences": [{"wi0": 0, "wi1": 2, "t0": 163.18, "t1": 166.55}]}
    out = source_screen.first_film_index(index)
    assert out["video"]["duration"] == 164.5
    assert [w["w"] for w in out["words"]] == ["ขอบคุณ", "ครับ"]
    source_screen.check_render({"keep": [[160.0, 164.5]]}, ev, None, ev.get("source_sha256"))


def test_a_branding_card_keeps_the_last_clear_frame_bound():
    import json
    import source_screen
    times = [0.0, 10.0, 12.0, 14.0]
    answer = json.dumps({"reviewed_all_frames": True, "branding_screen_present": True, "last_content_frame_id": 1,
                         "first_branding_frame_id": 2, "end_kind": "branding", "reason": "app outro"})
    ev = source_screen.interpret(answer, times, 14.0, 25.0)
    assert ev["safe_end_s"] == 10.0 and "departure_s" not in ev



def _short_source(monkeypatch):
    from PIL import Image
    from score import boards
    monkeypatch.setattr(boards, "grab", lambda *_a, **_k: Image.new("RGB", (160, 90), "red"))
    monkeypatch.setattr(source_screen.llm, "record", lambda *a, **k: None)


def test_an_unreadable_screen_answer_is_asked_again_with_room(tmp_path, monkeypatch):
    # Ticket #2347: a fallback model's answer with no JSON failed a first film outright.
    _short_source(monkeypatch)
    answers = iter(["The frames show a mascot on a red backdrop.",
                    '{"reviewed_all_frames":true,"branding_screen_present":false}'])
    caps = []
    def ask(*_a, max_tokens=None, **_k):
        caps.append(max_tokens)
        return next(answers)
    monkeypatch.setattr(source_screen.llm, "ask_vision", ask)
    result = source_screen.build("source.mp4", .2, 25, [], "sha", str(tmp_path),
        video_info={"duration": .2, "video_duration": .2, "fps": 25})
    assert caps == [1100, 3300]
    assert result["status"] == "verified"


@pytest.mark.parametrize("answer", ["no json at all", '{"reviewed_all_frames": tru',
                                    '{"reviewed_all_frames":true}'])
def test_a_still_unreadable_screen_answer_cuts_from_the_whole_source(tmp_path, monkeypatch, answer):
    _short_source(monkeypatch)
    monkeypatch.setattr(source_screen.llm, "ask_vision", lambda *a, **k: answer)
    with pytest.raises(source_screen.Unavailable):
        source_screen.build("source.mp4", .2, 25, [], "sha", str(tmp_path),
            video_info={"duration": .2, "video_duration": .2, "fps": 25})


def test_an_index_lease_follows_the_source_length():
    # #555: a 2.3-hour upload was ended at the flat six-hour lease twice.
    import config
    flat = config.cloudflare_timeout_for("index")
    assert config.index_lease_s(41.0) == flat
    assert config.index_lease_s(8352.725) == int(8352.725 * 4 + 1800) > flat
    assert config.index_lease_s(0, 9_983_859_062) > flat     # duration not known yet
    assert config.index_lease_s(10 ** 6) == config.INDEX_LEASE_MAX_S
    assert config.index_lease_s(None, None) == flat


def test_the_dispatcher_reads_the_index_duration_at_launch(monkeypatch):
    import remote
    monkeypatch.setattr(remote.dbx, "Db", lambda: type("D", (), {
        "run": lambda self, fn, *a, **k: {"max_duration_s": 8352.725, "total_bytes": 1},
        "reset": lambda self: None})())
    job = {"type": "index", "project_id": 6540,
           "payload": {"asset_id": 44693, "execution_shape": {"max_duration_s": 0.0}}}
    assert remote._call_lease_s(job) == int(8352.725 * 4 + 1800)
    assert remote._call_lease_s({"type": "final"}) == remote.config.cloudflare_timeout_for("final")


def test_a_slowed_overlay_inside_the_upload_does_not_cost_the_first_film():
    """Tickets #3567 #3568 (jobs 146836, 146837): a 6.0 s upload whose Director film slowed one
    overlay, 1.4 s to 4.37 s of source over 4.67 s of film. It was read as ending at 6.07 s."""
    from schemas import validate_edl
    edl = validate_edl({"keep": [[0., 6.]], "overlays": [
        {"id": "ov.b01.s1", "kind": "video", "asset_key": "original", "fit": "cover",
         "start": .67, "duration_s": .67, "source_start_s": 2.},
        {"id": "ov.b01.s2", "kind": "video", "asset_key": "original", "fit": "cover",
         "start": 1.33, "duration_s": 4.67, "source_start_s": 1.4,
         "rate": 0.6363636363636364}]}, 6.0).model_dump()
    assert edl["overlays"][1]["rate"] == pytest.approx(0.6363636363636364)
    evidence = {"status": "verified", "version": 1, "safe_end_s": 6., "source_duration_s": 6.,
                "source_sha256": "sha"}
    source_screen.check_render(edl, evidence, "original", "sha")
