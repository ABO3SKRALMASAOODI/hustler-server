from test_scene_fixture import check_account, check_display
import json
from types import SimpleNamespace

import wf1_alignment
import wf1_context
import wf1_coverage
import wf1_film
from test_wf1_take import quiet_engines  # noqa: F401


def test_local_example_keeps_the_documented_neighbor(tmp_path):
    words = [dict(w=t, start=i, end=i+.9) for i,t in enumerate(
        "this episode insurance or medicine the published study found".split())]
    windows = [dict(first=a,last=b,name=n,external=True,must_show=n) for a,b,n in
               [(2,2,"Insurance"),(4,4,"Medicine"),(5,8,"Study")]]
    row = dict(first=0,last=4,graphic_first=0,graphic_last=1,label="Where listeners stop")
    model = SimpleNamespace(ask=lambda *args,**kw:(json.dumps(dict(windows=windows,episode_examples=[row])),{}),
                            json_block=json.loads)
    plan = wf1_coverage.plan(words,"Signals",tmp_path,model)
    assert [(w["name"],w["say"]) for w in plan["windows"]] == [("Study","the published study found")]
    assert plan["episode_examples"] == [row]


def test_interview_gloss_alone_needs_no_external_research(tmp_path, monkeypatch):
    claim = dict(stance="definition",speaker="Guest",subject="CRM")
    def external(*args):
        raise AssertionError("Fetched evidence for an interview gloss")
    monkeypatch.setattr(wf1_context,"research",external)
    result = wf1_context.direct(dict(claims=[claim], windows=[]),tmp_path,None)
    assert result["spend"] == []


def test_example_definition_uses_one_reading_interval(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['Some people stop listening here.', 'We looked at this part of the episode.', 'Then we checked the next passage.'],
        1, 'Listener drop-off')


def test_complete_reply_uses_the_timed_turn_after_the_guest():
    index=dict(words=[dict(w=w,t0=a,t1=b) for w,a,b in
                      [("management.",0,1),("in",1.3,1.4),("fact,",1.4,1.7),("yes.",1.7,2)]],
               sentences=[dict(wi0=0,wi1=0),dict(wi0=1,wi1=3)])
    source=[(11.2,">> Yeah,"),(11.3,"in"),(11.4,"fact,"),(11.7,"yes.")]
    got=wf1_alignment.caption_words(index,source,10,"Yeah, in fact, yes.")
    assert [w["w"] for w in got] == ["management.","Yeah,","in","fact,","yes."]
    assert got[1] == dict(w="Yeah,",seg=1,start=1.2,end=1.3)


def test_definition_yields_after_its_own_clause(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['Then we checked our database.', 'We looked up the customer in our CRM.', 'We called her.'],
        1, 'Customer relationship management')


def test_second_use_of_data_keeps_its_own_caption(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['That is the data that comes out.', 'Then we looked at data from the study.'],
        0, 'Episode signals')


def test_printed_definition_leaves_the_live_example_readable(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['It came from the first edition.', 'Imagine a century passing in an hour.'],
        'Guest', [(1, 'personal_estimate', 'The clock is a comparison.')],
        dict(url="primary", publisher='Book publisher', supports='The definition appears in chapter two.'))


def test_print_reading_reserves_local_words_before_the_footage_request(tmp_path):
    words = [dict(w=t,start=i,end=i+.9) for i,t in enumerate(
        "the printed definition imagine a century in one hour then the filmed trial".split())]
    raw = dict(windows=[dict(first=0,last=12,external=True,name="The trial",must_show="The recorded trial")],
               print_readings=[dict(first=0,last=8)])
    model = SimpleNamespace(ask=lambda *a,**kw:(json.dumps(raw),{}),json_block=json.loads)
    plan = wf1_coverage.plan(words,"Clock",tmp_path,model)
    assert [(w["first"],w["last"],w["say"]) for w in plan["windows"]] == [(9,12,"then the filmed trial")]


def test_directed_definition_returns_to_the_live_example(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['I found this in the first edition.', 'The author gives us an example.', 'Imagine a century in one hour.'],
        0, 'First edition')
