from test_scene_fixture import check_display
from test_wf1_take import quiet_engines
import wf1_film  # initializes the workflow engine paths
import wf1_coverage as coverage


def test_resolver_checks_best_evidence_per_assertion_and_recovers():
    views = ["replica", "other angle", "original", "access log"]
    pictures = {"period": [dict(path=p, page=p) for p in views]}
    window = dict(first=2, last=8, name="period", say="early web", must_show="period hardware",
                  t0=.5, t1=4, archive_views=[["original", "other angle", "replica"]])
    def resolve(unavailable=()):
        looked = []
        def check(rows):
            looked.extend(r[4]["path"] for r in rows)
            return rows, dict(placements=[dict(ok=True, fit=9) for _ in rows], spend=[])
        rows, _ = coverage.checked_proposals(dict(windows=[window]), {}, pictures, 6, check,
                                             rejected={(0, p) for p in unavailable})
        return [r[4]["path"] for r in rows], looked
    assert resolve() == (["original", "access log"], ["original", "access log"])
    assert resolve(["original"])[0] == ["other angle", "access log"]


def test_history_keeps_directed_turn_and_its_source():
    from wf1_short import film_direction
    beats = [dict(role="figure", w=2), dict(role="turn", w=4)]
    authored = film_direction(dict(beats=beats, research_facts=[dict(facts=[dict(
        source=dict(url="episode", publisher="Podcast"), statement="The founder sought users.")])]))
    assert authored["director"]["beats"] == beats
    assert authored["research_facts"][0]["facts"][0]["source"]["publisher"] == "Podcast"


def test_selected_archive_still_settles_its_window_without_motion_research(monkeypatch):
    import wf1_short as wf
    from types import SimpleNamespace
    pack = dict(coverage=dict(windows=[dict(t0=0,t1=3)]))
    monkeypatch.setattr(wf.wf3, "load_pack", lambda ctx: pack)
    pic = dict(path="original.jpg", f=[3,93], window=0, selected_archive_view=True)
    report = dict(placements=[dict(id=0,ok=True,motion_ok=False)])
    assert not wf._rebuild_motion(SimpleNamespace(log=lambda _:None), {}, dict(beats=dict(pictures=[pic])), report, defer=True)
    measured = dict(holds=[[.1,3.1]], cuts_per_10s=1)
    assert wf.hold_windows(measured,pack["coverage"],[pic]) == []
    assert wf.hold_windows(measured,pack["coverage"],[dict(pic,f=[3,40])]) == [0]


def test_storage_figure_appears_on_the_bill(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['That was the first surprise.', 'We got an eight thousand dollar storage bill each month.', 'That changed the plan.'],
        1, '$8,000 monthly')
