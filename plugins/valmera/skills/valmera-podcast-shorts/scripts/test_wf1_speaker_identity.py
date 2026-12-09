"""Speaker identity against the faces on screen (9 Dec 2026 rating, Raj Shamani, cause 7): film 18 put the super
"COLIN" on Samir; payoffs and first frames landed on the listener (01, 03, 07, 13, 19)."""
import json

import numpy as np
import pytest

import wf1_film as film
import wf1_identity as ID
from test_wf1_take import _sup, quiet_engines  # noqa: F401 - the build's own quiet engines

RNG = np.random.default_rng(7)


@pytest.fixture
def no_director_moves(monkeypatch):
    """A long hold asks the Director for a move (a model call): these films answer with none."""
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda coverage, *a, **k: (list(coverage.get("moves") or []), []))


def unit(v):
    v = np.asarray(v, np.float32)
    return v / np.linalg.norm(v)


SAMIR, COLIN, RAJ = (unit(RNG.normal(size=128)) for _ in range(3))
BOX = dict(samir=[.30, .18, .40, .40], colin=[.60, .20, .68, .38], raj=[.45, .20, .55, .42])


def emb_near(v):
    return [round(float(x), 4) for x in unit(v + 0.15 * RNG.normal(size=128) / np.sqrt(128))]


def face(name, who="speaker", person=None, t0=0.0, t1=1.0):
    return dict(t0=t0, t1=t1, who=who, track=0 if who == "speaker" else None, person=person,
                shown=dict(samir=0, colin=1, raj=2)[name],
                box=dict(box=BOX[name], eyes=[[BOX[name][0] + .02, BOX[name][1] + .06], [BOX[name][2] - .02, BOX[name][1] + .06]],
                         path=[], samples=[]))


def seat(name, v):
    return dict(person=dict(samir=0, colin=1, raj=2)[name], frames=60, box=BOX[name],
                eyes=[[BOX[name][0] + .02, BOX[name][1] + .06], [BOX[name][2] - .02, BOX[name][1] + .06]],
                looks=[[1.0, *BOX[name]]], emb=emb_near(v))


def film18_cuts():
    """Film 18's take as wf1_speaker read it: Samir talks in his single, the show cuts to Raj listening, then a wide
    shot of the two hosts where Samir talks. The script labelled the whole turn 'Colin'."""
    return [dict(t0=0.0, t1=3.0, faces=[], spans=[face("samir", person=0, t0=0.0, t1=3.0)], people=[seat("samir", SAMIR)]),
            dict(t0=3.0, t1=4.0, faces=[], spans=[face("raj", "listener", t0=3.0, t1=4.0)], people=[seat("raj", RAJ)]),
            dict(t0=4.0, t1=7.0, faces=[], wide=True, spans=[face("samir", person=0, t0=4.0, t1=7.0)],
                 people=[seat("samir", SAMIR), seat("colin", COLIN)])]


CAST = dict(key="k", people=[dict(name="Samir Chaudry", role="host", emb=[float(x) for x in SAMIR], moments=[]),
                             dict(name="Colin Rosenblum", role="host", emb=[float(x) for x in COLIN], moments=[]),
                             dict(name="Raj Shamani", role="guest", emb=[float(x) for x in RAJ], moments=[])])


class NoModel:
    def ask(self, *a, **k):
        raise AssertionError("the cast names every talking face by signal: no model call")


def identity_of(tmp_path, monkeypatch, cuts, turns, cast=CAST, llm=None):
    """wf1_identity.read on a take, with the episode's cast given (its model and its moments are another test's)."""
    monkeypatch.setattr(ID, "episode_cast", lambda *a, **k: cast)
    (tmp_path / "source.mp4").write_bytes(b"x")
    (tmp_path / "words.json").write_text("[]")
    return ID.read(cuts, [], turns, about="Colin and Samir", participants=["Colin"], source=str(tmp_path / "source.mp4"),
                   words_path=str(tmp_path / "words.json"), run_dir=str(tmp_path / "run"), work=str(tmp_path / "work"),
                   llm=llm or NoModel())


def test_film18_a_turn_labelled_colin_over_samir_reads_samir_on_samirs_face(tmp_path, quiet_engines, no_director_moves, monkeypatch):
    cuts = film18_cuts()
    sup = _sup(tmp_path, cuts)
    turns = [dict(start=100.0, end=107.0, speaker="Colin")]
    identity = identity_of(tmp_path, monkeypatch, cuts, ID.local_turns(dict(window=[100.0], speaking_turns=turns)))
    assert identity["people"]["0"]["name"] == "Samir Chaudry" and identity["turns"] == ["0"]
    words = sup["words"]["words"]
    script = dict(title="Imposter", speaking_turns=turns, source_start=100.0, source_url="https://youtu.be/seWlwD8-5hg",
                  segments=[dict(say=" ".join(w["w"] for w in words if w["seg"] == i), pictures=[]) for i in (0, 1)])
    l1, beats = film.build(script, sup, "footage-cut", dict(turn_seg=1, coverage_final=True, speaker_identity=identity))
    credits = l1["interview_credits"]
    assert credits, "every talking framing of the turn carries its super"
    assert {c["name_super"] for c in credits} == {"Samir Chaudry"}           # never "Colin" on Samir
    metas = beats["face_metadata"]
    for c in credits:                                                         # each super sits on Samir's own framing
        assert metas[c["pic"]]["faces"][0][0] == pytest.approx(BOX["samir"][0], abs=.02)
    rows = beats["coverage"]["speaker_identity"]["supers"]
    assert {(r["label"], r["text"], r["face"], r["status"]) for r in rows} == {("Colin", "Samir Chaudry", "0", "repaired")}


def payoff_cuts():
    """The host (Samir) asks; the show holds him listening while the guest (Raj) starts the payoff; then Raj's single."""
    return [dict(t0=0.0, t1=3.0, faces=[], spans=[face("samir", person=0, t0=0.0, t1=3.0)], people=[seat("samir", SAMIR)]),
            dict(t0=3.0, t1=4.5, faces=[], spans=[face("samir", "listener", t0=3.0, t1=4.5)], people=[seat("samir", SAMIR)]),
            dict(t0=4.5, t1=7.0, faces=[], spans=[face("raj", person=2, t0=4.5, t1=7.0)], people=[seat("raj", RAJ)])]


def test_the_payoff_on_a_listener_moves_to_the_talkers_shot(tmp_path, quiet_engines, no_director_moves, monkeypatch):
    cuts = payoff_cuts()
    sup = _sup(tmp_path, cuts)
    turns = [dict(start=100.0, end=103.0, speaker="Samir"), dict(start=103.0, end=107.0, speaker="Raj Shamani")]
    identity = identity_of(tmp_path, monkeypatch, cuts, ID.local_turns(dict(window=[100.0], speaking_turns=turns)))
    assert identity["turns"] == ["0", "2"]
    words = sup["words"]["words"]
    script = dict(title="Payoff", speaking_turns=turns, source_start=100.0, source_url="u",
                  segments=[dict(say=" ".join(w["w"] for w in words if w["seg"] == i), pictures=[]) for i in (0, 1)])
    l1, beats = film.build(script, sup, "footage-cut", dict(turn_seg=1, coverage_final=True, speaker_identity=identity))
    turn_f = beats["turn_f"]
    assert 3.0 * 30 + 3 < turn_f < 4.5 * 30 + 3                               # the payoff opens while the show holds the host
    at = [it for it in l1["items"] if it["k"] == "shot" and it["f"][0] <= turn_f + 1 < it["f"][1]]
    assert at, "the take plays under the payoff"
    shot = at[0]
    assert beats["face_metadata"][shot["pic"]]["faces"][0][0] == pytest.approx(BOX["raj"][0], abs=.02)
    assert 4.5 <= shot["src"][0] and shot["src"][1] <= 7.0 + 1e-6            # Raj's own frames, not Samir listening
    payoff = next(r for r in beats["coverage"]["speaker_identity"]["talker"] if r["what"] == "payoff")
    assert payoff["status"] == "retimed" and payoff["person"] == "2"


def test_the_opening_shows_the_hooks_speaker_not_the_host_listening():
    """Films 01, 07 and 13 opened for 5-24 frames on a host listening while the guest's hook played."""
    cuts = [dict(t0=0.0, t1=0.8, faces=[], spans=[face("samir", "listener", t0=0.0, t1=0.8)], people=[seat("samir", SAMIR)]),
            dict(t0=0.8, t1=7.0, faces=[], spans=[face("raj", person=2, t0=0.8, t1=7.0)], people=[seat("raj", RAJ)])]
    pieces = film.take_pieces(cuts, 7.0)
    assert pieces[0]["f"][0] == 0 and pieces[0]["who"] == "listener"         # the show's own opening: the host
    identity = dict(people={"2": dict(name="Raj Shamani")}, turns=["2"])
    script = dict(speaking_turns=[dict(start=100.1, end=107.0, speaker="Raj Shamani")], source_start=100.0)
    who = ID.talker_at(identity, script, film.LEAD_F, film.FPS, film.LEAD_F)
    fixed, rows = ID.on_the_talker(pieces, cuts, [dict(what="opening", f=[0, 63], person=who)], fps=film.FPS, lead=film.LEAD_F)
    first = fixed[0]
    assert first["f"][0] == 0 and first["who"] == "speaker" and first["person"] == 2
    assert first["faces"][0]["box"] == BOX["raj"]
    # its picture is Raj's own frames from the end of his framing: no frame shows twice at the join
    src0 = max(first["f"][0] - film.LEAD_F, 0) / film.FPS + first["slip"]
    src1 = (first["f"][1] - film.LEAD_F) / film.FPS + first["slip"]
    assert 0.8 + 1.0 < src0 and src1 <= 7.0 + 1e-6
    assert [r["status"] for r in rows] == ["retimed"]


def test_a_wide_shot_frames_the_talker_inside_it():
    cuts = [dict(t0=0.0, t1=2.0, faces=[], wide=True, spans=[face("colin", "listener", t0=0.0, t1=2.0)],
                 people=[seat("colin", COLIN), seat("samir", SAMIR)]),
            dict(t0=2.0, t1=7.0, faces=[], spans=[face("samir", person=0, t0=2.0, t1=7.0)], people=[seat("samir", SAMIR)])]
    pieces = film.take_pieces(cuts, 7.0)
    fixed, rows = ID.on_the_talker(pieces, cuts, [dict(what="opening", f=[0, 63], person="0")], fps=30, lead=3)
    assert fixed[0]["faces"][0]["box"] == BOX["samir"] and fixed[0]["person"] == 0 and not fixed[0].get("slip")
    assert rows[0]["status"] == "reframed"


def test_a_turn_whose_voice_is_off_camera_moves_its_super_to_where_he_talks():
    pieces = [dict(f=[0, 60], who="listener", person=None, key="a"), dict(f=[60, 200], who="speaker", person=2, key="b")]
    identity = dict(people={"2": dict(name="Raj Shamani", how="cast face")}, turns=[None, None])
    turns = [dict(start=0.0, end=1.9, speaker="Raj Shamani"), dict(start=8.0, end=9.0, speaker="Colin")]
    credits, rows = ID.place_supers(turns, pieces, identity, fps=30, lead=3)
    assert credits == [dict(f=[60, 200], pic="b", name_super="Raj Shamani", identity="2",
                            source_evidence=dict(url=None, time_s=0.0))]
    assert [r["status"] for r in rows] == ["moved", "no frame shows him"]      # nothing dropped unsaid


def test_an_unnamed_face_keeps_the_label_marked_unverified():
    pieces = [dict(f=[0, 100], who="speaker", person=5, key="a")]
    credits, rows = ID.place_supers([dict(start=0.0, end=3.0, speaker="The host")], pieces, dict(people={}, turns=["5"]),
                                    fps=30, lead=3)
    assert credits[0]["name_super"] == "The host" and rows[0]["status"] == "unverified"


def test_the_cast_names_faces_by_signal_and_the_model_names_the_rest(tmp_path, monkeypatch):
    """A face the cast does not hold is named by one model call that sees the conversation and his pictures."""
    cuts = film18_cuts()
    cast = dict(key="k", people=[dict(name="Raj Shamani", role="guest", emb=[float(x) for x in RAJ], moments=[]),
                                 dict(name="Samir Chaudry", role="host", emb=None, moments=[])])
    seen = {}

    class Model:
        def ask(self, system, content, **k):
            data = json.loads(content[0]["text"])
            seen.update(faces=[f["face"] for f in data["faces"]], pictures=sum(1 for c in content if c.get("type") == "image"))
            return json.dumps(dict(people=[dict(face="0", name="Samir Chaudry", why="Raj answers him by name")])), dict(model="m", usd=0.01)

        def json_block(self, t):
            return json.loads(t)
    pic = dict(type="image", source=dict(type="base64", media_type="image/jpeg", data=""))
    (tmp_path / "take.mp4").write_bytes(b"x")
    monkeypatch.setattr(ID, "episode_cast", lambda *a, **k: cast)
    (tmp_path / "source.mp4").write_bytes(b"x")
    (tmp_path / "words.json").write_text("[]")
    got = ID.read(cuts, [], [dict(start=0.0, end=7.0, speaker="Colin")], about="", participants=["Colin"],
                  take_src=str(tmp_path / "take.mp4"), source=str(tmp_path / "source.mp4"), words_path=str(tmp_path / "words.json"),
                  run_dir=str(tmp_path / "run"), work=str(tmp_path / "work"), llm=Model(), picture=lambda *a, **k: pic)
    assert seen["faces"] == ["0"] and seen["pictures"] == 2                   # only the unnamed talker is asked about
    assert got["people"]["0"]["name"] == "Samir Chaudry" and got["people"]["0"]["how"] == "model"
    assert got["people"]["2"]["name"] == "Raj Shamani" and got["people"]["2"]["how"] == "cast face"
    assert got["people"]["1"]["name"] is None                                 # Colin never talks here: nobody asks


def test_the_episode_cast_reads_each_moments_talking_face(tmp_path, monkeypatch):
    """The cast's model names the moments; the signal reads the face that talks in each; one odd moment is outvoted."""
    words = tmp_path / "words.json"
    words.write_text(json.dumps([[1.0, "hi"], [2.0, "Samir"]]))
    faces = {10.0: SAMIR, 50.0: SAMIR, 90.0: COLIN, 200.0: RAJ}
    monkeypatch.setattr(ID, "read_moment", lambda ff, src, t0, t1, folder, read_take=None:
                        (unit(faces[t0] + 0.05 * RNG.normal(size=128) / np.sqrt(128)), 4.0, [t0 + 1, *BOX["samir"]]))

    class Model:
        n = 0

        def ask(self, system, content, **k):
            self.n += 1
            assert "[1.0] hi Samir" in content
            return json.dumps(dict(people=[dict(name="Samir Chaudry", role="host"), dict(name="Raj Shamani", role="guest")],
                                   moments=[dict(name="Samir Chaudry", t0=10.0, t1=16.0, why="asked by name"),
                                            dict(name="Samir Chaudry", t0=50.0, t1=56.0, why="says his name"),
                                            dict(name="Samir Chaudry", t0=90.0, t1=96.0, why="answered by name"),
                                            dict(name="Raj Shamani", t0=200.0, t1=206.0, why="asked by name")])), dict(model="m", usd=0.02)

        def json_block(self, t):
            return json.loads(t)
    model = Model()
    cast = ID.episode_cast(str(tmp_path / "run"), "/source.mp4", str(words), "about", "ffmpeg", model)
    people = {p["name"]: p for p in cast["people"]}
    assert float(np.dot(people["Samir Chaudry"]["emb"], SAMIR)) > 0.9 and float(np.dot(people["Raj Shamani"]["emb"], RAJ)) > 0.9
    assert [m["agrees"] for m in people["Samir Chaudry"]["moments"]] == [True, True, False]
    again = ID.episode_cast(str(tmp_path / "run"), "/source.mp4", str(words), "about", "ffmpeg", model)
    assert model.n == 1 and again["people"] == cast["people"] and not again.get("fresh")   # one reading a run
