"""The take follows who speaks and moves like an editor; the clip keeps a breath before the end card (19 Nov rating,
causes static-take and clip-edges)."""
import os

import pytest

import wf1_film as film


def cuts_two_shot():
    """The show's own edit: one two-shot (the guest on the left speaks, then the host on the right), then a single."""
    zuck = dict(box=[.28, .19, .36, .38], eyes=[[.30, .26], [.34, .26]], path=[])
    wang = dict(box=[.65, .17, .74, .40], eyes=[[.67, .25], [.72, .25]], path=[])
    return [dict(t0=0.0, t1=4.0, faces=[dict(box=wang["box"], eyes=wang["eyes"], score=1.0)],
                 spans=[dict(t0=0.0, t1=2.5, who="speaker", box=zuck, track=1), dict(t0=2.5, t1=4.0, who="speaker", box=wang, track=0)]),
            dict(t0=4.0, t1=7.0, faces=[dict(box=zuck["box"], eyes=zuck["eyes"], score=1.0)],
                 spans=[dict(t0=4.0, t1=4.6, who="quiet", box=None), dict(t0=4.6, t1=7.0, who="speaker", box=zuck, track=0)])]


def test_take_pieces_frame_whoever_speaks_and_punch_in_on_the_payoff():
    pieces = film.take_pieces(cuts_two_shot(), 7.0, punch=[int(5.5 * 30) + 3])
    assert [p["f"] for p in pieces] == [[0, 78], [78, 123], [123, 168], [168, 213]]
    assert pieces[0]["faces"][0]["box"][0] == .28            # the guest speaking, not the bigger face beside him
    assert pieces[1]["faces"][0]["box"][0] == .65            # the host's answer: a cut inside the show's two-shot
    assert pieces[2]["faces"][0]["box"][0] == .28            # the quiet start of the single keeps the speaker's framing
    assert [p["punch"] for p in pieces] == [False, False, False, True]


def test_old_cuts_without_spans_stay_one_piece_a_shot():
    cuts = [dict(t0=0.0, t1=3.0, faces=[dict(box=[.4, .2, .5, .4], eyes=[[.42, .27], [.48, .27]], score=1.0)]),
            dict(t0=3.0, t1=6.0, faces=[])]
    pieces = film.take_pieces(cuts, 6.0)
    assert [p["f"] for p in pieces] == [[0, 93], [93, 183]]
    assert pieces[0]["faces"] and pieces[1]["faces"] == []


def test_stress_moves_break_the_holds_the_director_left():
    holds = [[30, 200], [300, 330]]
    stress = [(40, 0.9), (100, 0.7), (150, 0.95), (195, 1.0), (310, 0.9)]
    assert film.stress_moves(holds, stress) == [100, 150]                 # every part left under three seconds
    long = [[0, 400]]
    stress = [(f, 0.5) for f in range(0, 400, 20)] + [(200, 1.0), (90, 0.9), (300, 0.9)]
    got = film.stress_moves(long, stress)
    assert 200 in got and 90 in got and 300 in got
    edges = [0] + got + [400]
    assert max(b - a for a, b in zip(edges, edges[1:])) <= 90


def _sup(tmp_path, cuts):
    words = "My favorite use case is having it coach me between the rounds and that is a hard problem".split()
    wj = dict(duration=7.0, words=[dict(w=w, start=round(.1 + i * .36, 3), end=round(.38 + i * .36, 3), seg=0 if i < 9 else 1)
                                   for i, w in enumerate(words)])
    return dict(words=wj, work=str(tmp_path), ffmpeg="ffmpeg", pictures={}, footage=[], narration="/take.mp4",
                take=dict(path="/take.mp4", w=1920, h=1080, fps=30, dur=7.0, faces=[], cuts=cuts),
                coverage=dict(words=wj["words"], moves=[], windows=[]))


@pytest.fixture
def quiet_engines(monkeypatch):
    monkeypatch.setattr(film.F, "voice_stress", lambda sup: [])
    monkeypatch.setattr(film.F, "engines_finish", lambda l1, *a, **k: l1)
    import placement_check
    monkeypatch.setattr(placement_check, "check", lambda rows, *a, **k: (rows, dict(placements=[], rejected=[], spend=[])))


def test_build_frames_the_speaker_ends_after_a_breath_and_flashes_the_turn(tmp_path, quiet_engines):
    words = _sup(tmp_path, cuts_two_shot())
    script = dict(title="Coach", segments=[dict(say=" ".join(w["w"] for w in words["words"]["words"] if w["seg"] == i), pictures=[])
                                           for i in (0, 1)])
    l1, beats = film.build(script, words, "footage-cut", dict(turn_seg=1, coverage_final=True))
    last_word_f = round(words["words"]["words"][-1]["end"] * 30) + 3
    # the programme holds its breath after the last word (the clip kept it); the card joins after it
    assert beats["dur_f"] == min(last_word_f + film.BREATH_F, round(7.0 * 30) + 3)
    assert beats["voice_f"][1] == last_word_f
    # the take is cut where the speaker changes inside the show's two-shot, and punches in on the payoff
    pieces = beats["coverage"]["take_pieces"]
    assert any(p["punch"] for p in pieces) and len(pieces) >= 4
    assert beats["finishes"]["flashes"] == 1
    assert beats["turn_f"] in [it["f"][0] for it in l1["items"] if it["k"] == "flash" and it.get("mode") == "fill"]
    metas = beats["face_metadata"]
    takes = [it for it in l1["items"] if it["k"] == "shot"]
    assert {metas[it["pic"]]["face_h"] for it in takes if not metas[it["pic"]]["face_h"] == film.PUNCH_FACE_H} == \
        {film.medium_face_h([[0, 0, 0, .19]], 1080), film.medium_face_h([[0, 0, 0, .23]], 1080)}
    assert any(metas[it["pic"]]["face_h"] == film.PUNCH_FACE_H for it in takes)
    assert all(metas[it["pic"]]["max_up"] == film.TAKE_UP for it in takes)


def test_the_medium_leaves_room_for_a_real_punch_in():
    """A face 20% of a 1080p two-shot reaches the 3x ceiling at a 0.3 share: the medium widens so the payoff's
    close-up is still 1.3x tighter (19 Nov: every 'move' on the take was 4-7%)."""
    assert film.medium_face_h([[.3, .2, .08, .2]], 1080) == pytest.approx(3.0 / 1.3 * .2 * 1080 / 1920, abs=1e-4)
    assert film.medium_face_h([[.3, .2, .2, .5]], 2160) == film.TAKE_FACE_H         # a big face in 4K: the references' medium
    assert film.medium_face_h([], 1080) == film.TAKE_FACE_H


def test_a_payoff_near_a_framings_edge_punches_that_framing():
    cuts = cuts_two_shot()
    near_start = film.take_pieces(cuts, 7.0, punch=[80])                 # 2 frames into the host's answer
    assert [p["punch"] for p in near_start] == [False, True, False]
    near_end = film.take_pieces(cuts, 7.0, punch=[120])                  # 3 frames before the single's cut
    assert [p["punch"] for p in near_end] == [False, False, True]


def test_the_punch_in_is_on_the_one_speaking_never_a_listener():
    """b7c90a: the payoff over the host laughing must not become a close-up on the host."""
    cuts = cuts_two_shot()
    cuts[0]["spans"][1]["who"] = "listener"                                # the show's camera on the host while the guest talks
    pieces = film.take_pieces(cuts, 7.0, punch=[100], until=200)           # the payoff opens in the listener span
    assert [p["who"] for p in pieces][:2] == ["speaker", "listener"]
    assert not pieces[1]["punch"] and [p["punch"] for p in pieces if p["punch"]] == [True]
    punched = next(p for p in pieces if p["punch"])
    assert punched["who"] == "speaker" and punched["f"][0] >= 100
    # a payoff that ends before any speaker framing opens has no punch-in at all
    assert not any(p["punch"] for p in film.take_pieces(cuts, 7.0, punch=[100], until=110))
    # a listener framing 3 frames before its cut: still never the listener
    near_end = film.take_pieces(cuts, 7.0, punch=[120], until=200)
    assert [p["punch"] for p in near_end] == [False, False, True] and near_end[2]["who"] == "speaker"


def _flash_frames(l1):
    return [it["f"][0] for it in l1["items"] if it["k"] == "flash" and it.get("mode") == "fill"]


@pytest.mark.parametrize("lag", [2, -3])
def test_the_payoff_flash_lands_on_a_real_cut(tmp_path, quiet_engines, monkeypatch, lag):
    """A payoff 2 frames into a framing (the framing is the punch, cut at its start) or 3 frames before a cut (the
    next framing is the punch): the white flash sits on that cut, never on the payoff's word inside a shot."""
    words = _sup(tmp_path, cuts_two_shot())
    script = dict(title="Coach", segments=[dict(say=" ".join(w["w"] for w in words["words"]["words"] if w["seg"] == i), pictures=[])
                                           for i in (0, 1)])
    turn_word = next(w for w in words["words"]["words"] if w["seg"] == 1)
    turn_f = round(turn_word["start"] * 30) + film.LEAD_F - 1
    cut_f = turn_f - lag                                                   # where the show's camera cuts, near the payoff
    import wf1_coverage                                                    # the director is not asked here (no model in tests)
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda coverage, *a, **k: (list(coverage.get("moves", [])), []))
    cuts = cuts_two_shot()
    t = (cut_f - film.LEAD_F) / 30
    cuts[0]["t1"] = cuts[1]["t0"] = cuts[0]["spans"][1]["t1"] = cuts[1]["spans"][0]["t0"] = t
    cuts[1]["spans"][0]["t1"] = max(cuts[1]["spans"][0]["t1"], t + 0.2)
    words["take"]["cuts"] = cuts
    l1, beats = film.build(script, words, "footage-cut", dict(turn_seg=1, coverage_final=True))
    assert beats["turn_f"] == turn_f
    starts = {it["f"][0] for it in l1["items"] if it["k"] == "shot"}
    assert cut_f in starts and turn_f not in starts
    assert _flash_frames(l1) == [cut_f]
    assert set(_flash_frames(l1)) <= starts


def test_a_rebuild_with_no_open_holds_adds_no_stress_moves(tmp_path, quiet_engines, monkeypatch):
    """The pack's coverage is reused by retries and resumes: a second build whose holds are all broken (here the
    director's moves now cover them) must not break the first build's stale holds again."""
    import functools
    import json as _json
    from types import SimpleNamespace
    import wf1_coverage
    asked = []
    director = SimpleNamespace(ask=lambda *a, **k: (asked.append(1) or '{"moves": []}', {}), json_block=_json.loads)
    monkeypatch.setattr(wf1_coverage, "speaker_moves", functools.partial(wf1_coverage.speaker_moves, llm=director))
    monkeypatch.setattr(film.F, "voice_stress", lambda sup: [(f, 0.5 + (f % 7) / 10) for f in range(0, 240, 10)])
    one_shot = [dict(t0=0.0, t1=7.0, faces=[dict(box=[.4, .2, .5, .4], eyes=[[.42, .27], [.48, .27]], score=1.0)])]
    sup = _sup(tmp_path, one_shot)
    script = dict(title="Coach", segments=[dict(say=" ".join(w["w"] for w in sup["words"]["words"] if w["seg"] == i), pictures=[])
                                           for i in (0, 1)])
    _, first = film.build(script, sup, "footage-cut", dict(turn_seg=1, coverage_final=True))
    assert asked and sup["coverage"]["unresolved_holds"] and first["coverage"]["stress_moves"]
    sup["coverage"]["moves"] = [dict(word=4, why="the turn of the claim"), dict(word=15, why="the hard part")]
    _, second = film.build(script, sup, "footage-cut", dict(turn_seg=1, coverage_final=True))
    assert sup["coverage"]["unresolved_holds"] == [] and second["coverage"]["stress_moves"] == []


@pytest.mark.parametrize("story_word,punched", [(7, False), (3, True)])
def test_the_story_turn_flash_lands_on_a_real_cut(tmp_path, quiet_engines, monkeypatch, story_word, punched):
    """Integration of the craft and take lanes (20 Nov): the story turn's flash lands on a real cut, never on a join of
    its own inside a continuous shot. Since 08c8d142 (23 Nov) a story turn that no footage covers and that comes more
    than three seconds before the payoff is the speaker's punch-in (a real cut to the close-up framing), so its flash
    lands on that cut; a story turn near the payoff never splits the take and its flash snaps to the show's own cut."""
    words = _sup(tmp_path, cuts_two_shot())
    for i, w in enumerate(words["words"]["words"]):
        w["seg"] = 0 if i < story_word else 1 if i < 15 else 2
    script = dict(title="Coach", segments=[dict(say=" ".join(w["w"] for w in words["words"]["words"] if w["seg"] == i), pictures=[])
                                           for i in (0, 1, 2)])
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda coverage, *a, **k: (list(coverage.get("moves", [])), []))
    l1, beats = film.build(script, words, "footage-cut", dict(turn_seg=2, story_turn_seg=1, coverage_final=True))
    starts = {it["f"][0] for it in l1["items"] if it["k"] == "shot"}
    story_f = beats["story_turn_f"]
    flashes = _flash_frames(l1)
    assert story_f is not None and set(flashes) <= starts
    framing = next((p for p in beats["coverage"]["take_pieces"] if p["f"][0] == story_f), None)
    if punched:
        assert framing and framing["punch"] and story_f in flashes
    else:
        assert framing is None and story_f not in starts
        real = sorted(f for f in starts if 0 < f and abs(f - story_f) <= 30)
        assert real and min(real, key=lambda f: (abs(f - story_f), f)) in flashes


def test_scarce_footage_keeps_live_argument_and_attributes_listener_cut(tmp_path,quiet_engines,monkeypatch):
    import wf1_coverage
    face=dict(box=[.36,.15,.65,.54],eyes=[[.43,.28],[.56,.28]],score=1.)
    cuts=[dict(t0=a,t1=b,faces=[face],spans=[dict(t0=a,t1=b,who=who,box=face,track=0)])
          for a,b,who in [(0,12,"speaker"),(12,16,"listener")]]
    sup=_sup(tmp_path,cuts)
    for word in sup["words"]["words"]:
        word["start"]*=3.0
        word["end"]*=3.0
    sup["take"]["dur"]=sup["words"]["duration"]=16.
    monkeypatch.setattr(wf1_coverage,"speaker_moves",lambda *a:([dict(word=4,why="turn to the answer")],[]))
    lines=[" ".join(w["w"] for w in sup["words"]["words"] if w["seg"]==i) for i in (0,1)]
    script=dict(title="Coach",source_credit="Interview",source_start=120,source_url="https://example.org/interview",
                segments=[dict(say=line,pictures=[]) for line in lines])
    script["speaking_turns"] = [dict(start=120,end=136,speaker="The coach")]
    sup["coverage"]["source_reading"] = dict(inserts=[],quote_segments=[0])
    l1,beats=film.build(script,sup,"footage-cut",dict(coverage_final=True))
    credits = l1["interview_credits"]
    assert credits and {row["name_super"] for row in credits} == {"The coach"}
    assert all(row["source_evidence"]["url"] == script["source_url"] for row in credits)
    listener = 12 * film.FPS + film.LEAD_F
    assert all(row["f"][1] <= listener for row in credits)
    assert not any(i.get("fact_type") for i in l1["items"])


def test_a_local_card_repair_preserves_other_frames_layer_identity():
    def ids(extra):
        p=film.F.Plan({}, {}, frame_ids=True)
        if extra:p.page([300,340],"#010203")
        a=p.shot([0,120],"main",[0,0,1,1])
        b=p.word([3,25],"Hello","cap",.1,.7)
        return a["id"],b["id"]
    assert ids(False)==ids(True)


def test_archival_credit_quotes_event_date_independently_of_recollection():
    rec=dict(faces=[{}],source=dict(url="archive",channel="Berkeley",title="Algorithms (DataEDGE Conference 2012)"))
    assert film.archive_event(rec)=="DataEDGE Conference 2012"
    rec["source"].update(title="Intro to Big Data - UC Berkeley AmpLab 2013",upload_date="20171015")
    assert film.archive_event(rec)=="UC Berkeley AmpLab 2013"
    rec["source"]["title"]="Intro to Big Data"
    assert film.archive_event(rec)==""

    rec["source"]["title"]="Transit Across Africa - September 2017"
    assert film.archive_event(rec)==""


def test_full_page_year_cards_and_archival_footage_own_distinct_frames(tmp_path,quiet_engines,monkeypatch):
    import placement_check,wf1_coverage
    sup=_sup(tmp_path,cuts_two_shot())
    rec=dict(path="/archive.mp4",w=1920,h=1080,seconds=2.,src=[0.,47/30],audit_until=100)
    rec["provider"]="primary-document"
    sup["archived_placement_plan"]=dict(run_id="copy",rows=[[53,100,"clip","Lab",rec]],
                                      report=dict(contract=placement_check.CONTRACT,rejected=[],placements=[]))
    pages=dict(dev="type_run",words=["2009","2010"],f=[72,115])
    monkeypatch.setattr(film._director(),"palette_asks",lambda *a:([pages],[]))
    monkeypatch.setattr(wf1_coverage,"speaker_moves",lambda *a:([],[]))
    script=dict(title="Interview",segments=[dict(say=" ".join(w["w"] for w in sup["words"]["words"] if w["seg"]==i),pictures=[]) for i in (0,1)])
    scene,beats=film.build(script,sup,"footage-cut",dict(coverage_final=True,director=dict(by="director")))
    assert any(all(ask.get(k) == v for k,v in pages.items()) for ask in scene["devices"])
    shot=beats["pictures"][0]
    assert shot["f"]==shot["visible_f"]==[53,72] and shot["source_slice"]==pytest.approx([0.,19/30],abs=1e-4)
    window = next(it for it in scene["items"] if it.get("source_ink") and it["f"] == [53,72])
    assert window["crop"] == [0,0,1,1]
    assert any(it["k"] == "shot" and it["pic"] == "plate" and it["f"] == window["f"] for it in scene["items"])


def test_source_chart_precedes_face_fit_and_type(tmp_path, quiet_engines):
    from PIL import Image
    path = str(tmp_path / "screen.png")
    Image.new("RGB", (1920,1080)).save(path)
    pack = _sup(tmp_path, cuts_two_shot())
    words = pack["coverage"]["words"]
    source = dict(path=path,t=1.5,shot=[0,4],w=1920,h=1080,box=[.30,.19,.79,.66],
                  tile=[.79,.21,1,.43],first=3,last=8,shows="Pull requests per week by rank")
    pack["coverage"]["source_reading"] = dict(inserts=[source],quote_segments=[])
    script = dict(source_credit="Interview",source_start=100,source_url="https://example.org/interview",
                  segments=[dict(say=" ".join(w["w"] for w in words if w["seg"]==i),pictures=[]) for i in (0,1)])
    director = dict(asks=[dict(dev="diecut",at=dict(w=4,seg=0,word=words[4]["w"]),args={})])
    scene, beats = film.build(script,pack,"window",dict(coverage_final=True,director=director))
    evidence, = [p for p in beats["pictures"] if p.get("mode")=="source-insert"]
    card, = [i for i in scene["items"] if i.get("pic")==evidence["pic"] and i["k"]=="card"]
    assert card["crop"]==source["box"] and card["f"]==evidence["f"]
    assert evidence["source_evidence"]["time_s"]==101.5
    assert abs(card["w"]*1080/(card["h"]*1920) - .49*1920/(.47*1080)) < .002
    assert any(i.get("src") and i["f"]==card["f"] for i in scene["items"] if i["k"]=="card")
    assert not any(d["dev"]=="diecut" for d in scene.get("devices",[]))
    assert any(i["k"]=="shot" and i["f"][0]>=card["f"][1] and i["pic"]!="plate" for i in scene["items"])


def test_same_source_frame_and_words_reuse_the_joint_reading(tmp_path):
    import json
    from types import SimpleNamespace
    from PIL import Image
    import wf1_coverage

    path = tmp_path / "original.png"
    Image.new("RGB",(160,90)).save(path)
    frames = [dict(path=str(path),t=1,shot=[0,2])]
    words = [dict(w="Here",seg=0,start=.1,end=.3),dict(w="look",seg=0,start=.3,end=1)]
    calls = []
    def ask(system,content,**kwargs):
        assert content[-1]["type"]=="image"
        calls.append(1)
        return json.dumps(dict(entities=[],windows=[],moves=[],quote_segments=[],
                          source_inserts=[dict(first=0,last=1,frame=0,box=[.1,.2,.7,.8],shows="source chart")])),{}
    llm = SimpleNamespace(ask=ask,json_block=json.loads)
    for name in ("original.png","copied.png"):
        copied = tmp_path / name
        copied.write_bytes(path.read_bytes())
        frames[0]["path"] = str(copied)
        plan = wf1_coverage.plan(words,"Chart",str(tmp_path),llm,frames=frames)
        assert plan["source_reading"]["inserts"][0]["path"]==str(copied)
        assert plan["windows"]==[] and plan["source_reading"]["quote_segments"]==[]
    assert len(calls)==1

def test_explanatory_closeup_stays_inside_the_verified_live_tile():
    from wf1_source_frame import presenter_crop
    share = dict(tile=[.79,.21,1,.43],t=1.5,shot=[0,8],w=1920,h=1080)
    host = [dict(box=[.87,.25,.93,.39])]
    tile,(l,t,r,b) = presenter_crop([share],host,[2,6],1080/(1920*.76))
    assert .79 <= l <= .87 < .93 <= r <= 1 and (t,b)==(.21,.43)
    assert presenter_crop([share],host,[9,12],.75) is None
    assert presenter_crop([share],[dict(box=[.12,.15,.31,.60])],[2,6],.75) is None


def test_authored_interview_layout_preserves_source_corners(tmp_path, quiet_engines, monkeypatch):
    import wf1_coverage
    import wf1_source_frame
    cuts = cuts_two_shot()
    pack = _sup(tmp_path, cuts)
    reading = wf1_source_frame.bind(pack["coverage"], [dict(t=2.,shot=[0,4])], dict(authored_frames=[0]))
    pack["coverage"]["source_reading"] = reading
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *args: ([], []))
    script = dict(title="Report", source_start=100., source_credit="Interview", source_url="interview-url",
                  segments=[dict(say=" ".join(w["w"] for w in pack["words"]["words"] if w["seg"]==i),pictures=[]) for i in (0,1)])
    scene, beats = film.build(script, pack, "archive-reel", dict(coverage_final=True))
    cards = [it for it in scene["items"] if it.get("source_frame")]
    assert cards and all(it["crop"] == [0,0,1,1] and it["w"]*1080/(it["h"]*1920)==pytest.approx(16/9,abs=.001)
                         for it in cards)
    assert sum(it["f"][1]-it["f"][0] for it in cards) == 4*30 + film.LEAD_F
    assert all(r["url"]=="interview-url" for r in beats["coverage"]["authored_source"])
    assert any(it.get("pic","").startswith("own:") and it["k"]=="shot" for it in scene["items"])


def test_m09_comparison_is_one_speaker_graphic_and_the_archive_keeps_its_words(tmp_path, quiet_engines):
    import json
    from types import SimpleNamespace
    import wf1_coverage as coverage
    import wf1_display

    words = "Imagine another 500 horsepower in your Ford Explorer it could rip the chassis off. Databricks started doing dashboards.".split()
    words = [dict(w=w, start=.2+i*.37, end=.53+i*.37, seg=int(i>=14)) for i,w in enumerate(words)]
    script = dict(title="500 Extra Horsepower", idea=dict(why="Imagined horsepower illustrates unused capacity."),
                  direction="Land on Databricks dashboards.", segments=[dict(say=" ".join(w["w"] for w in words if w["seg"]==i),
                                                                            pictures=[]) for i in (0,1)])
    compare = dict(first=0,last=13,premise="More power?",consequence="Same chassis")
    named = [dict(name=name,must_show=brief) for name,brief in
             [("Ford Explorer","An SUV"),("Databricks","Original dashboard demonstration")]]
    def ask(prompt, content, **kw):
        assert json.loads(content)["story"]["meaning"] == script["idea"]["why"]
        return json.dumps(dict(comparisons=[compare], entities=[dict(name="Ford Explorer",word_ids=[6,7])],
                               windows=[dict(first=a,last=b,external=True,**n) for (a,b),n in zip([(0,13),(14,17)],named)])), {}
    pack = _sup(tmp_path, cuts_two_shot())
    pack["words"] = dict(words=words, duration=7.)
    plan = coverage.plan(words,script["title"],str(tmp_path),SimpleNamespace(ask=ask,json_block=json.loads),
                         named=named,story=coverage.story_context(script))
    pack["coverage"] = plan
    assert [(w["name"],w["first"],w["last"]) for w in plan["windows"]] == [("Databricks",14,17)]
    assert [r["name"] for r in coverage.research_names(plan)] == ["Databricks"]
    assert wf1_display.editorial(SimpleNamespace(args={}),script,pack)["comparisons"] == [compare]
    # No new search on a missing archive while exercising the ordinary score composer.
    scene, beats = film.build(script,pack,"footage-cut",dict(coverage_final=True))
    from test_wf1_display_facts import said_on_screen
    said_on_screen(scene, words, range(14))
    assert not beats["display_facts"]
    assert coverage.outside_comparisons(plan["windows"][0],0,17,plan) == (14,17)


def test_adjacent_survey_rows_reuse_clean_panel_then_show_live_speaker(tmp_path, quiet_engines, monkeypatch):
    from PIL import Image
    import wf1_coverage
    import wf1_source_frame as source

    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *args: ([], []))
    pack = _sup(tmp_path, [])
    words = pack["coverage"]["words"]
    for w,text in zip(words, "FY27 culture survey Work-Life Blend 60% Action is 66% Each year I promise it could be 30% instead".split(), strict=True):
        w["w"] = text
    path = str(tmp_path / "survey.png")
    Image.new("RGB", (1920, 1080)).save(path)
    frames = [dict(path=path, t=2., shot=[0., 7.])]
    overview = [.45, .30, .86, .75]
    blend, action = [.50, .64, .85, .74], [.49, .60, .85, .73]
    tile = [.79, .21, 1., .43]
    result = dict(source_panels=[dict(frame=0, box=overview)], presenter_tiles=[dict(frame=0, box=tile)],
                  source_inserts=[dict(first=0,last=2,panel=0,speaker=0,shows="FY27 favorability"),
                                  dict(first=3,last=5,panel=0,box=blend,speaker=0,shows="Work & Life Blend 60%"),
                                  dict(first=6,last=8,panel=0,box=action,speaker=0,shows="Action 66%")],
                  speaker_inserts=[dict(first=9,last=17,speaker=0)], authored_frames=[0])
    pack["coverage"]["source_reading"] = source.bind(pack["coverage"], frames, result)
    script = dict(source_credit="Interview", source_start=100, source_url="interview-url",
                  segments=[dict(say=" ".join(w["w"] for w in words if w["seg"]==i),pictures=[]) for i in (0,1)])
    claim = dict(speaker="Guest", report="The promise recurs")
    pages = [dict(first=10,last=12,facts=[dict(value=claim["report"],chain=claim,source={})]),
             dict(first=14,last=17,facts=[dict(value="Possibly lower",chain=dict(claim,stance="personal_estimate"),
                                               attribution="Guest",source={})])]
    scene, beats = film.build(script, pack, "window", dict(coverage_final=True, research_facts=pages))
    rows = [p for p in beats["pictures"] if p["mode"]=="source-insert"]
    assert [r["source_crop"] for r in rows] == [overview, blend, action]
    assert [r["clause"] for r in rows] == ["FY27 culture survey", "Work-Life Blend 60%", "Action is 66%"]
    assert all(a["f"][1]==b["f"][0] for a,b in zip(rows,rows[1:]))
    assert len({r["pic"] for r in rows})==1
    for row in rows:
        assert row["source_evidence"]["time_s"]==102
        assert any(it.get("src") and it["f"]==row["f"] for it in scene["items"])
    assert any(it.get("presenter_insert") and it["crop"]==tile for it in scene["items"])
    # Research claims and their estimate labels stay in the record; the survey panel and live speaker keep the frame.
    assert beats["display_facts"] == []
    assert "Possibly lower" in [p["facts"][0]["value"] for p in beats["research_facts"]]
    assert not any(it.get("t") == "Possibly lower" for it in scene["items"])
    assert source.shared_presenter_region(pack["coverage"]["source_reading"]) == tile
    repaired, report = film.build(script, pack, "window", dict(coverage_final=True,
        reframe=[dict(window=rows[1]["source_slot"], path=path)]))
    assert [p["source_crop"] for p in report["pictures"]] == [overview, overview, action]
    assert [p["reframed"] for p in report["pictures"]] == [False, True, False]
    assert repaired["dur_f"] == scene["dur_f"]
    late = dict(frames[0],shot=[4.,7.])
    unrelated = source.bind(pack["coverage"], [late], result)
    assert unrelated["inserts"] == []
    # The same coverage call owns acquisition. Leave the first subsequent external
    # subject in research when an external window overlaps its locally served lead-in.
    import json
    from types import SimpleNamespace
    answer = dict(result, speaker_inserts=[], windows=[dict(first=5, last=12, name="Survey follow-up",
                  external=True, must_show="The follow-up event")])
    llm = SimpleNamespace(ask=lambda *a,**k:(json.dumps(answer),{}), json_block=json.loads)
    plan = wf1_coverage.plan(words, "Survey", str(tmp_path), llm, frames=frames)
    assert [(w["first"],w["last"]) for w in plan["windows"]] == [(9,12)]


def test_m12_live_account_owns_its_report_and_lamp_payoff(tmp_path, quiet_engines, monkeypatch):
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    pack = _sup(tmp_path,cuts_two_shot())
    words = pack["words"]["words"]
    phrase = "actually making decisions"
    for row, token in zip(words[13:16], phrase.split()):
        row["w"] = token
    script = dict(title="The People Making Decisions", source_credit="All-In Podcast",
                  segments=[dict(say=" ".join(w["w"] for w in words if w["seg"]==s),pictures=[]) for s in (0,1)])
    claim = dict(speaker="Jason Calacanis", report="Asked the bot to join every Slack channel as him.")
    report = dict(first=4, last=8, facts=[dict(chain=claim, value=claim["report"],source={})])
    ask = dict(dev="lamp", at=dict(w=13,seg=1,word="actually"), until=dict(w=15,seg=1,word="decisions"),args=dict(t=phrase))
    scene, beats = film.build(script,pack,"prints",dict(coverage_final=True,display_facts=[report],
        display=[dict(seg=1,text=phrase,key="actually",role="payoff")], director=dict(asks=[ask])))
    assert beats["display_facts"] == [] and not beats["coverage"].get("authored_source")
    assert any(it["k"]=="shot" and it.get("src") and it["f"][0] <= 50 < it["f"][1] for it in scene["items"])
    assert any(row["text"] == phrase for row in beats["display"])
    assert any(it["dev"]=="lamp" and it["t"]==phrase for it in scene["devices"])
    assert not any(it.get("role")=="big" and it.get("t","").lower() in phrase for it in scene["items"])


def test_source_strip_has_a_reading_seat_and_close_follows_the_reaction(tmp_path, quiet_engines, monkeypatch):
    from PIL import Image
    import placement_check
    import wf1_coverage

    pack = _sup(tmp_path, cuts_two_shot())
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *args: ([], []))
    words = pack["words"]["words"]
    script = dict(title="Report", source_url="interview", segments=[
        dict(say=" ".join(w["w"] for w in words if w["seg"] == seg), pictures=[]) for seg in (0, 1)])
    path = tmp_path / "ranked-row.jpg"
    Image.new("RGB", (1103, 189), "white").save(path)
    rec = dict(path=str(path), w=1103, h=189, provider="primary-document", page="paper",
               credit="Xavier Amatriain", attribution="Top 10 for Xavier", faces=[],
               document=dict(page=4, detail=[.03,.05,.41,.95]))
    pack["archived_placement_plan"] = dict(run_id="copy", rows=[[18, 87, "photo", "Netflix", rec]],
                                           report=dict(contract=placement_check.CONTRACT, spend=[]))
    pack["coverage"]["source_reading"] = dict(authored_shots=[[4.,7.]], reactions=[dict(first=15,last=16)])
    fact = dict(statement="Spark ran collaborative filtering.", attribution="Matei Zaharia and coauthors",
                relation="UC Berkeley Spark technical report", value="May 7, 2010", publication_date="May 7, 2010", source=dict(url="paper",publisher="UC Berkeley EECS"))
    scene, beats = film.build(script, pack, "prints", dict(turn_seg=1, research_facts=[dict(first=2,last=8,facts=[fact])]))
    fragment, = [i for i in scene["items"] if i.get("document_excerpt")]
    assert fragment["crop"] == rec["document"]["detail"]
    assert fragment["w"] * 360 >= 290 and fragment["h"] * 640 > 97
    # The cited statement is research: it stays in the record and the document itself carries the evidence.
    assert beats["display_facts"] == [] and beats["research_facts"][0]["facts"] == [fact]
    assert not any(i.get("v") == "quote_body" for i in scene["items"])
    assert any(i.get("role") == "cap" and i["f"][0] < 87 and i["f"][1] > 18 for i in scene["items"])
    wide = [i for i in scene["items"] if i.get("source_frame")]
    reaction = round(words[15]["start"] * 30) + film.LEAD_F
    assert any(i["f"][0] <= reaction < i["f"][1] for i in wide)
    assert all(i["f"][1] < beats["dur_f"] for i in wide)
    assert any(i["k"] == "shot" and i["pic"].startswith("own:") and i["f"][1] == beats["dur_f"]
               for i in scene["items"])

    end_page = dict(first=17, last=17, facts=[fact])
    scene, _ = film.build(script, pack, "prints", dict(turn_seg=1, research_facts=[end_page]))
    closing_word = round(words[17]["start"] * 30) + film.LEAD_F
    # A research page on the closing word stays in the record: the live speaker holds the close.
    assert any(i["k"] == "shot" and str(i.get("pic","")).startswith("own:") and i["f"][0] <= closing_word < i["f"][1]
               for i in scene["items"])


def test_close_landscape_speaker_keeps_the_sides_of_the_head(tmp_path, quiet_engines, monkeypatch):
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage,"speaker_moves",lambda *a: ([],[]))
    face = dict(box=[.27,.12,.61,.83], eyes=[[.36,.4],[.49,.4]], score=1.)
    pack = _sup(tmp_path,[dict(t0=0,t1=7,faces=[face])])
    script = dict(segments=[dict(say="speaker",pictures=[]) for _ in range(2)])
    scene,_ = film.build(script,pack,"archive-reel",dict(coverage_final=True))
    assert any(it.get("source_frame") and it.get("crop") and it["crop"][0] < .27 and it["crop"][2] > .61
               and it.get("src") and it["f"][0]<=44<it["f"][1] for it in scene["items"])


def test_repeated_document_reframe_changes_the_drawn_card(tmp_path, quiet_engines, monkeypatch):
    import json
    from PIL import Image
    import placement_check
    import wf1_coverage
    import wf1_short as wf

    pack = _sup(tmp_path, cuts_two_shot())
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *args: ([], []))
    words = pack["words"]["words"]
    script = dict(title="Search", segments=[
        dict(say=" ".join(w["w"] for w in words if w["seg"] == seg), pictures=[]) for seg in (0, 1)])
    path = tmp_path / "answer-and-citation.jpg"
    Image.new("RGB", (720, 616)).save(path)
    original = tmp_path / "original-image"
    Image.new("RGB", (842, 842), "navy").save(original, format="PNG")
    detail = [.009, .407, .991, .995]
    rec = dict(path=str(path), w=720, h=616, faces=[], provider="primary-document", page="publisher/search",
               window=1, document=dict(page=1, detail=detail, box=[.065,.067,.921,.798],
                                       sha256=placement_check.file_digest(str(original))))
    pack["pictures"] = {"AI chatbots": [rec]}
    pack["archived_placement_plan"] = dict(run_id="copy", rows=[[40, 77, "photo", "AI chatbots", rec]],
                                           report=dict(contract=placement_check.CONTRACT, spend=[]))
    def compose(findings):
        return film.build(script, pack, "footage-cut", dict(coverage_final=True, reframe=findings))

    previous, beats = compose([])
    picture, = beats["pictures"]
    finding = dict(window=1, path=str(path), source_crop=detail, f=picture["f"], fault="reframe",
                   origin_sha256=placement_check.file_digest(str(path)), source=rec["page"],
                   review_key="first", framing_key=wf.framing_key(previous, 40, 77))
    retry = dict(finding, fault="contradiction", reframed=True, review_key="again")
    (tmp_path/"render_rejected.json").write_text(json.dumps([finding, retry, retry]))
    (tmp_path/"render_rejected_contract.json").write_text(json.dumps(placement_check.CONTRACT))
    reviews = [dict(key=k, fault="reframe", ok=False) for k in ("first", "again")]
    (tmp_path/"render_reviews.json").write_text(json.dumps([dict(contract=placement_check.CONTRACT, placements=reviews)]))
    findings = wf.current_rejections(str(tmp_path))
    assert findings == [finding]
    repaired, beats = compose(findings)
    card, = [it for it in repaired["items"] if it.get("document_excerpt")]
    assert card["crop"] == beats["pictures"][0]["source_crop"] == [0., 0., 1., 1.]
    assert repaired["assets"][card["pic"]]["path"] == str(original)
    assert beats["pictures"][0]["origin"] == str(path)
    assert wf.framing_key(repaired, 40, 77) != finding["framing_key"]
    assert wf.unrepaired(dict(picture, reframed=True), findings)
    assert not wf.unrepaired(beats["pictures"][0], findings)


def test_conditional_analogy_reveals_full_caption_on_the_spoken_image(tmp_path, quiet_engines, monkeypatch):
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *args: ([], []))
    pack = _sup(tmp_path, [])
    tokens = "I believe if it keeps getting better who stays in control if goals diverge we become pets".split()
    words = [dict(w=w,start=.1+i*.37,end=.4+i*.37,seg=0) for i,w in enumerate(tokens)]
    pack["words"]["words"] = pack["coverage"]["words"] = words
    comparison = dict(first=2,last=16,premise="If goals diverge",consequence="We could become pets",
                      reveal=16,steps=[dict(at=2,label="If capability grows",gesture=True),
                                      dict(at=7,label="Who stays in control?"),dict(at=11,label="If goals diverge")])
    pack["coverage"]["comparisons"] = [comparison]
    script = dict(title="Control", segments=[dict(say=" ".join(tokens), pictures=[])])
    report = dict(first=7,last=10,facts=[dict(source=dict(url="episode"), value="Could lose control",
                  chain=dict(speaker="Guest",subject="Guest",interview="episode"))])
    scene, _ = film.build(script, pack, "archive-reel", dict(coverage_final=True,
                          display_facts=[report], caption_ends=[1,6,10,13,16]))
    reveal = film.Clock.f(words[-1]["start"] + film.LEAD_F/film.FPS)
    texts = [it for it in scene["items"] if it["k"] == "word"]
    assert all(it["f"][0] >= reveal for it in texts if "pets" in it["t"].lower())
    assert any(it["t"].lower() == "we become pets" and it["role"] == "cap" for it in texts)
    assert any(it["k"]=="shot" and scene["assets"][it["pic"]].get("path")==pack["take"]["path"]
               and it["f"][0] <= 45 < it["f"][1] for it in scene["items"])
    assert not any(it.get("role") != "cap" and "who stays in control" in it["t"].lower() for it in texts)


def test_live_interview_uses_both_camera_tiles_and_captions_its_own_account(tmp_path, quiet_engines, monkeypatch):
    """A source split with a masthead, followed by an interviewee speaking for himself (Musk 35)."""
    from PIL import Image, ImageDraw
    import subprocess
    import wf1_coverage
    from scene.compile import compile as compile_scene
    from scene.run import stills
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *args: ([], []))
    frame = Image.new("RGB", (640,360))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((16,52,313,307), fill="#4788c0")
    draw.rectangle((325,52,623,307), fill="#d98549")
    draw.text((28,15), "The original interview", fill="white")
    frame.save(tmp_path / "source.png")
    movie = str(tmp_path / "take.mp4")
    subprocess.run(["ffmpeg","-v","error","-loop","1","-i",str(tmp_path/"source.png"),
                    "-t","7","-pix_fmt","yuv420p","-c:v","libx264",movie], check=True)
    pack = _sup(tmp_path,cuts_two_shot())
    pack["take"].update(path=movie,w=640,h=360)
    pack["coverage"]["source_reading"] = dict(authored_shots=[[0.,4.]])
    words = pack["words"]["words"]
    script = dict(title="Interview",source_url="episode",segments=[
        dict(say=" ".join(w["w"] for w in words if w["seg"]==i)) for i in (0,1)])
    page = dict(first=11,last=17,facts=[dict(source=dict(url="episode"),
        value="The guest's assessment.",chain=dict(speaker="Guest",subject="Guest",report="The guest's assessment."))])
    scene, beats = film.build(script,pack,"archive-reel",dict(coverage_final=True,research_facts=[page]))
    plan = compile_scene(scene,str(tmp_path),size=(270,480),segment=False)
    image = stills(plan,[36])[36]
    # The original cameras are side by side. Sample both in the fitted live image.
    blue, orange = image[220,67,:3], image[220,202,:3]
    assert int(blue[2]) > int(blue[0])+55
    assert int(orange[0]) > int(orange[2])+55
    assert any(it.get("role")=="cap" and it["f"][0] <= 155 < it["f"][1] for it in plan.items)
    assert beats["display_facts"] == [] and beats["research_facts"] == [page]


def _action_build(tmp_path, monkeypatch, next_row=None):
    import placement_check
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    pack = _sup(tmp_path, [dict(t0=0.0, t1=7.0, faces=[])])
    pack["coverage"]["windows"] = [dict(t0=.9, t1=4.0, single_action=True, first=2, last=10),
                                   dict(t0=4.0, t1=6.5, first=11, last=17)]
    clip = dict(window=0, path="/clip.mp4", w=1280, h=720, fps=30, src=[0, 1.0], verified_motion=True, fit=9,
                action_box=[.1, .2, .6, .5], attribution="WeatherService +29", action_caption="WeatherService shows +29",
                source=dict(url="https://example.com/v", channel="Weather Channel"))
    rows = [[30, 60, "clip", "weather", clip]] + ([next_row] if next_row else [])
    pack["archived_placement_plan"] = dict(rows=rows, report=dict(contract=placement_check.CONTRACT, placements=[]),
                                           run_id="action")
    words = pack["words"]["words"]
    script = dict(title="Coach", segments=[dict(say=" ".join(w["w"] for w in words if w["seg"] == i), pictures=[])
                                           for i in (0, 1)])
    l1, beats = film.build(script, pack, "window", dict(coverage_final=True))
    return l1, beats


def _bases(l1, f):
    return [it for it in l1["items"] if it["k"] in ("shot", "card") and it["f"][0] <= f < it["f"][1]]


def test_a_verified_action_hands_back_to_the_take_with_its_credit(tmp_path, quiet_engines, monkeypatch):
    """26 Nov: the clip cut back to the live speaker where the action ended, but its result credit ran on for three
    seconds over the speaker. The row, its picture and its credit end together."""
    l1, beats = _action_build(tmp_path, monkeypatch)
    clip = [p for p in beats["pictures"] if p["name"] == "weather"]
    assert [p["f"] for p in clip] == [[30, 60]] and clip[0]["action_end"] == 60
    credit = [it for it in l1["items"] if it["k"] == "word" and "Weather Channel" in it.get("t", "")]
    assert clip[0]["source_evidence"] == dict(url="https://example.com/v", channel="Weather Channel")
    assert all(it["f"][1] <= 60 for it in credit)
    for f in range(60, 90):
        assert [it.get("pic") for it in _bases(l1, f) if it["k"] == "shot"] in (["main"], ["own:cut1"])
        assert not any("Weather" in (it.get("t") or "") for it in l1["items"] if it["f"][0] <= f < it["f"][1])


def test_a_verified_action_one_frame_short_of_the_next_picture_never_leaves_an_empty_frame(tmp_path, quiet_engines, monkeypatch):
    photo = [61, 91, "photo", "other", dict(window=1, path="/p.jpg", w=1000, h=1000)]
    l1, beats = _action_build(tmp_path, monkeypatch, photo)
    for f in range(30, 91):
        assert _bases(l1, f), f                                    # a picture on every frame
    assert any(it["k"] == "card" and it["f"] == [30, 61] for it in l1["items"])


def test_a_moving_head_fills_the_portrait_frame_and_the_crop_follows_it(tmp_path, quiet_engines, monkeypatch):
    """Coherence round 4: a speaker who leans across his webcam frame was shown as a 16:9 window on dark for 19 s.
    He fills the portrait frame; the compositor's seats follow his tracked head and keep the source's marks out."""
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    monkeypatch.setattr(film, "take_marks", lambda take, sup: [[.78, .86, .98, .98]])
    samples = [[round(i * .1, 2), .25 + .3 * i / 70, .13, .47 + .3 * i / 70, .75] for i in range(71)]
    head = dict(box=[.25, .13, .47, .75], eyes=[[.32, .4], [.40, .4]], samples=samples)
    cuts = [dict(t0=0, t1=7, faces=[dict(box=head["box"], eyes=head["eyes"], score=1.)],
                 spans=[dict(t0=0, t1=7, who="speaker", box=head, track=0)])]
    pack = _sup(tmp_path, cuts)
    script = dict(segments=[dict(say="speaker", pictures=[]) for _ in range(2)])
    scene, beats = film.build(script, pack, "archive-reel", dict(coverage_final=True))
    assert not any(it.get("source_frame") for it in scene["items"])
    takes = [it for it in scene["items"] if it["k"] == "shot" and str(it.get("pic")).startswith(("main", "own:"))]
    assert sum(it["f"][1] - it["f"][0] for it in takes) >= .9 * beats["dur_f"]
    layout = scene["speaker_layout"]
    assert all(m["marks"] == [[.78, .86, .98, .98]] and m["track"] for m in layout.values())


def test_a_head_wider_than_the_portrait_crop_keeps_its_fitted_panel_only_there(tmp_path, quiet_engines, monkeypatch):
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    monkeypatch.setattr(film, "take_marks", lambda take, sup: [])
    assert .30 * (1 + 2 * film.HEAD_MARGIN) > (1080 / 1920) / (1920 / 1080)
    face = dict(box=[.35, .10, .65, .80], eyes=[[.45, .4], [.55, .4]], score=1.)
    pack = _sup(tmp_path, [dict(t0=0, t1=7, faces=[face])])
    script = dict(segments=[dict(say="speaker", pictures=[]) for _ in range(2)])
    scene, _ = film.build(script, pack, "archive-reel", dict(coverage_final=True))
    assert any(it.get("source_frame") for it in scene["items"])


def test_name_runs_name_a_person_once_across_his_run_of_pictures():
    named = [(3, 15, "Robin Dunbar", "v1"), (15, 26, "Robin Dunbar", "v2"), (26, 38, "Other", "v3"),
             (38, 50, "Robin Dunbar", "v4"), (112, 143, "Robin Dunbar", "v5"), (639, 683, "Alexander Booth, Texas Rangers", "v6")]
    runs = film.name_runs(named)
    assert [(a, b, pic) for a, b, t, pic in runs if t == "Robin Dunbar"] == [(3, 15, "v1"), (15, 26, "v2"), (38, 50, "v4")]
    assert [(a, b) for a, b, t, _ in runs if t.startswith("Alexander")] == [(639, 683)]
    assert [len(g) for g in film.label_groups(runs)] == [3, 1, 1]       # Dunbar: one label across the short gap


def test_a_planned_label_on_short_pictures_is_drawn(tmp_path, quiet_engines, monkeypatch):
    """Round 4, Ghodsi 30: "Robin Dunbar" was planned on a 31-frame picture and dropped for being under its reading
    time, so a bearded man spoke under Ghodsi's voice unnamed. A planned label is always drawn."""
    from PIL import Image
    import placement_check
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    monkeypatch.setattr(film, "take_marks", lambda take, sup: [])
    pack = _sup(tmp_path, cuts_two_shot())
    words = pack["words"]["words"]
    script = dict(title="Dunbar", segments=[dict(say=" ".join(w["w"] for w in words if w["seg"] == s), pictures=[]) for s in (0, 1)])
    rows = []
    for k, (a, b) in enumerate(((18, 30), (30, 44))):
        path = tmp_path / f"dunbar{k}.jpg"
        Image.new("RGB", (1280, 720), (90 + 40 * k, 80, 70)).save(path)
        rows.append([a, b, "photo", "Robin Dunbar", dict(path=str(path), w=1280, h=720, faces=[], name_super="Robin Dunbar",
                                                         page=f"https://example.org/{k}", window=0)])
    pack["archived_placement_plan"] = dict(run_id="copy", rows=rows, report=dict(contract=placement_check.CONTRACT, spend=[]))
    scene, beats = film.build(script, pack, "footage-cut", dict(coverage_final=True))
    drawn = [it for it in scene["items"] if it["k"] == "word" and it.get("name_picture")]
    assert {it["t"] for it in drawn} == {"ROBIN DUNBAR"}
    assert min(it["f"][0] for it in drawn) == 18 and max(it["f"][1] for it in drawn) == 44
    assert len({it["text_group"] for it in drawn}) == 1
    assert [x["text"] for x in beats["labels"]] == ["Robin Dunbar", "Robin Dunbar"]


def _dip_clip(path, ffmpeg):
    """4 s of a bright picture with a source fade to near-black at 1.5-1.8 s."""
    import subprocess
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x8a8a8a:s=320x180:r=30:d=4",
                    "-vf", "drawbox=x=0:y=0:w=iw:h=ih:color=black@1:t=fill:enable='between(t,1.5,1.8)'",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=60)


def test_a_clean_slice_moves_off_a_near_black_dip_inside_the_clip(tmp_path):
    """Round 4, Ghodsi 01: the AMPLab window fell from luma 135 to 19 inside its supplied clip (a source transition)
    while its words were captioned. The slice is moved by measured luma to a stretch with no dip."""
    import shutil
    import brand
    ffmpeg = brand.FF if os.path.isfile(brand.FF) else shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("no ffmpeg")
    clip = tmp_path / "clip.mp4"
    _dip_clip(clip, ffmpeg)
    rec = film.clean_slice(dict(path=str(clip), src=[1.0, 2.2]), ffmpeg)
    a, b = rec["src"]
    assert abs((b - a) - 1.2) < 1e-6 and (b <= 1.45 or a >= 1.85)
    assert rec["dip_moved"]["was"] == [1.0, 2.2]
    clean = dict(path=str(clip), src=[2.0, 3.5])
    assert film.clean_slice(clean, ffmpeg) is clean                 # a slice with no dip is left as it is
    long = film.clean_slice(dict(path=str(clip), src=[0.2, 3.9]), ffmpeg)
    assert long["src"][0] >= 1.8 or long["src"][1] <= 1.5            # no clean stretch that long: the longest clean one


def test_a_named_third_party_is_shown_where_his_mouth_is_still():
    """Round 4, Ghodsi 30: Dunbar spoke into a microphone under Ghodsi's voice. The slice of a named person's clip
    moves to the stretch where his measured mouth motion is lowest; a stretch no quieter keeps the slice."""
    talk = [(round(i / 15, 3), 6.0 if i < 15 else 0.8) for i in range(1, 30)]      # talking for 1 s, then listening
    assert film.quiet_window(talk, 0.4, 0.2) >= 1.0
    flat = [(round(i / 15, 3), 3.0) for i in range(1, 30)]
    assert film.quiet_window(flat, 0.4, 0.2) is None
    assert film.quiet_window(talk, 0.4, 0.2, avoid=[1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8]) is None or \
        film.quiet_window(talk, 0.4, 0.2, avoid=[1.2]) >= 1.25


def test_our_label_replaces_the_sources_burned_in_lower_third(tmp_path, quiet_engines, monkeypatch):
    """Round 4, Ghodsi 30: the source's "Jackie Brosamer / Block" lower third stood under our own super. A clip we
    name ourselves is cut clear of its seated label and fills the phone; the name is our label."""
    import placement_check
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    monkeypatch.setattr(film, "take_marks", lambda take, sup: [])
    seen = []

    def clear(rec, ffmpeg, work):
        seen.append(rec["path"])
        return dict(rec, path=rec["path"] + ".cleared.mp4", h=860, text_cleared=dict(from_path=rec["path"])), "cleared"
    monkeypatch.setattr(placement_check, "clear_seated_text", clear)
    pack = _sup(tmp_path, cuts_two_shot())
    words = pack["words"]["words"]
    script = dict(title="Customers", segments=[dict(say=" ".join(w["w"] for w in words if w["seg"] == s), pictures=[]) for s in (0, 1)])
    rec = dict(path=str(tmp_path / "jackie.mp4"), w=1920, h=1080, src=[0.0, 1.4], faces=[], name_super="Jackie Brosamer, Block",
               attribution="Jackie Brosamer, Block", verified_motion=False, source=dict(url="https://example.org/v"), window=0)
    pack["archived_placement_plan"] = dict(run_id="copy", rows=[[30, 72, "clip", "Block", rec]],
                                           report=dict(contract=placement_check.CONTRACT, spend=[]))
    scene, beats = film.build(script, pack, "footage-cut", dict(coverage_final=True))
    assert seen == [rec["path"]]
    placed = [p for p in beats["pictures"] if p["kind"] == "clip"]
    assert placed and placed[0]["path"].endswith(".cleared.mp4") and placed[0]["mode"] == "bleed"
    assert {it["t"] for it in scene["items"] if it["k"] == "word" and it.get("name_picture")} == {"JACKIE BROSAMER, BLOCK"}


def test_the_take_is_framed_on_one_frames_head_not_the_box_round_everywhere_it_went(tmp_path, quiet_engines, monkeypatch):
    """Round 4, Ghodsi 30: the speaker span's face box was 0.42 of the picture wide (the envelope of a moving head),
    his head 0.21. Framed on the envelope the take could not fill the portrait frame. The take's face is the median
    tracked head; the compositor follows the rest."""
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    monkeypatch.setattr(film, "take_marks", lambda take, sup: [])
    samples = [[round(i * .1, 2), .30 + .25 * i / 70, .12, .51 + .25 * i / 70, .70] for i in range(71)]
    head = dict(box=[.30, .12, .76, .70], eyes=[[.45, .35], [.60, .35]], samples=samples)
    cuts = [dict(t0=0, t1=7, faces=[dict(box=head["box"], eyes=head["eyes"], score=1.)],
                 spans=[dict(t0=0, t1=7, who="speaker", box=head, track=0)])]
    pack = _sup(tmp_path, cuts)
    scene, _ = film.build(script=dict(segments=[dict(say="speaker", pictures=[]) for _ in range(2)]), sup=pack,
                          style_id="footage-cut", direction=dict(coverage_final=True))
    assert not any(it.get("source_frame") for it in scene["items"])
    face = scene["speaker_layout"]["main"]["faces"][0]
    assert abs(face[2] - .21) < .011 and abs((face[0] + face[2] / 2) - .53) < .02
    assert film.tracked_face([[0, 0, .4, .5, .2]], []) == [[0, 0, .4, .5, .2]]


def test_a_dip_never_moves_the_slice_into_another_camera_shot(tmp_path):
    """Review, round 5 (#6): with no clean stretch of full length the slice took the longest clean stretch anywhere in
    the file, footage nobody had checked. It stays inside the camera shots the slice already shows."""
    import shutil
    import subprocess
    import brand
    ffmpeg = brand.FF if os.path.isfile(brand.FF) else shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("no ffmpeg")
    clip = tmp_path / "two-shots.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x8a8a8a:s=320x180:r=30:d=2",
                    "-f", "lavfi", "-i", "color=c=0xe0e0e0:s=320x180:r=30:d=4", "-filter_complex",
                    "[0:v]drawbox=x=0:y=0:w=iw:h=ih:color=black@1:t=fill:enable='between(t,1.0,1.3)'[a];[a][1:v]concat=n=2:v=1[v]",
                    "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=60)
    rec = film.clean_slice(dict(path=str(clip), src=[0.5, 1.8]), ffmpeg)
    a, b = rec["src"]
    assert rec.get("dip_moved") and b <= 2.0 + 1e-6 and (b <= 1.0 or a >= 1.3)     # the grey shot, never the bright one


def test_the_quiet_stretch_needs_his_face_and_stays_in_the_shot():
    """Review, round 5 (#5): frames with no face found (a slide, a wide without him) kept the last face box and read as
    a still mouth, so the quiet stretch landed on something else. Only frames where his face is found are measured, a
    stretch needs his face in most frames, and the move stays inside the slice's own shot."""
    talking = [(round(i / 15, 3), 6.0) for i in range(1, 15)]
    slide = [(round(i / 15, 3), None) for i in range(15, 30)]                         # a cutaway: no face
    assert film.quiet_window(talking + slide, 0.4, 0.2) is None
    listening = [(round(i / 15, 3), 0.5) for i in range(30, 45)]
    rows = talking + slide + listening
    assert film.quiet_window(rows, 0.4, 0.2) >= 1.9                                    # a quiet stretch, his face in most frames
    assert film.quiet_window(rows, 0.4, 0.2, within=(0.0, 1.9)) is None                # but not past the shot's cut


def test_mouth_motion_measures_nothing_where_no_face_is_found(tmp_path):
    import shutil
    import subprocess
    import brand
    ffmpeg = brand.FF if os.path.isfile(brand.FF) else shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("no ffmpeg")
    clip = tmp_path / "slide.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=320x180:r=30:d=2", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=60)
    rows = film.mouth_motion(str(clip), ffmpeg, faces=[[.4, .3, .2, .4]])
    assert rows and all(e is None for _, e in rows)
    rec = dict(path=str(clip), src=[0.2, 0.8], name_super="Robin Dunbar", faces=[])
    assert film.quiet_slice(rec, ffmpeg) is rec


def test_a_display_row_of_a_supered_name_is_left_to_the_super(tmp_path, quiet_engines, monkeypatch):
    """Round 5, Ghodsi 14: "Ali Ghodsi" was drawn as a big display word in italic serif under the "ALI GHODSI, CEO,
    DATABRICKS" super, one name twice in two typefaces."""
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    pack = _sup(tmp_path, cuts_two_shot())
    words = pack["words"]["words"]
    for row, token in zip(words[13:15], ("Ali", "Ghodsi")):
        row["w"] = token
    script = dict(title="Ghodsi", speaking_turns=[dict(start=0, end=30, speaker="Ali Ghodsi")],
                  segments=[dict(say=" ".join(w["w"] for w in words if w["seg"] == s), pictures=[]) for s in (0, 1)])
    scene, beats = film.build(script, pack, "prints", dict(coverage_final=True,
                              display=[dict(seg=1, text="Ali Ghodsi", key="Ghodsi", role="payoff")]))
    assert not any(it.get("role") == "big" and "ghodsi" in str(it.get("t", "")).lower() for it in scene["items"])
