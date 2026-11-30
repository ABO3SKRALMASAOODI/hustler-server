from test_scene_fixture import check_account
from test_wf1_take import quiet_engines
import wf1_coverage as coverage
import wf1_display as display


def test_route_research_keeps_independent_artifacts_and_groups_testimony(tmp_path):
    import json
    from types import SimpleNamespace
    words = [dict(w=str(i), start=i, end=i+1) for i in range(10)]
    route = dict(first=1, last=7, speaker="Guest", title="Customer feedback",
                 steps=[dict(at=2, label="Product"), dict(at=5, label="Engineering")])
    def window(i, **extra):
        return dict(first=i,last=i,name=str(i),must_show=str(i),external=True,**extra)
    result = dict(windows=[window(0),window(2,evidence_role="example"),window(4),
                           window(6,evidence_role="independent"),window(9)], handoffs=[route])
    model = SimpleNamespace(ask=lambda *a, **k:(json.dumps(result),{}),json_block=json.loads)
    actual = coverage.plan(words,"Title",tmp_path,model)
    assert [w["first"] for w in actual["windows"]] == [0,2,6,9]
    assert actual["handoffs"] == [route]


def test_timestamp_is_the_interview_and_independent_scope_survives():
    episode = "https://www.youtube.com/watch?v=episode"
    assert display.same_recording(episode, episode + "&t=1239s")
    assert not display.same_recording(episode, "https://example.org/paper#t=1239")


def test_social_estimate_and_workplace_analogy_keep_their_origins(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['There may be about a hundred and fifty social ties.', 'Think about how our product team talks to sales.'],
        'Guest', [(1, 'framework', 'Customer feedback goes from product to sales.')],
        dict(url="primary", publisher='Dunbar paper', supports='The estimate concerns about 150 social ties.'))


def test_introductory_example_reads_the_whole_phrase_and_exits_before_the_handoff():
    words = [dict(w=str(i),start=i,end=i+1,seg=i//4) for i in range(12)]
    route = dict(first=0,last=11,steps=[dict(at=8,label="Product"),dict(at=10,label="Sales")])
    windows = [dict(first=2,last=4),dict(first=6,last=7,evidence_role="example")]
    coverage.fit_route_examples(windows,[route],words)
    assert (windows[1]["first"],windows[1]["last"],windows[1]["say"]) == (5,7,"5 6 7")
    assert coverage.outside_comparisons(windows[1],0,11,dict(handoffs=[route])) == (5,7)
