from test_scene_fixture import check_account, check_display
import wf1_coverage as coverage
import wf1_film as film
from test_wf1_take import quiet_engines  # noqa: F401


def test_example_carries_the_claim_outside_its_short_picture_window():
    window = dict(name="Business software", say="Some have been around for a century.",
                  claim="Some firms still operate applications developed decades ago.",
                  must_show="First-party documentation of continued application compatibility",
                  t0=4.8, t1=6.5)
    assert coverage.footage_segment(0, window)["claim"] == window["claim"]
    picture = dict(path="/page.jpg", page="publisher", w=800, h=600)
    row, = coverage.proposals(dict(windows=[window]), {}, {window["name"]: [picture]})
    assert row[4]["claim"] == window["claim"]


def test_qualitative_evidence_keeps_its_original_statement(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['Some of these applications have been around for decades.'],
        'Guest', [(0, 'observation', 'The applications survived.')],
        dict(url="primary", publisher='IBM', supports='IBM supports applications refined over decades.'))


def test_reaction_credit_and_live_closing_record(tmp_path, quiet_engines, monkeypatch):
    from test_wf1_display_facts import material
    _, script, pack = material(tmp_path)
    monkeypatch.setattr(coverage, "speaker_moves", lambda *a: ([], []))
    words = pack["words"]["words"]
    first = next(i for i,w in enumerate(words) if w["seg"] == 4)
    last = next(i for i,w in enumerate(words) if w["seg"] == 5)
    pack["take"]["cuts"] = [dict(t0=a,t1=b,faces=[],spans=[dict(t0=a,t1=b,who=who)])
                            for a,b,who in [(0,27,"speaker"),(27,31,"listener"),(31,38.14,"speaker")]]
    interview = dict(url="episode",publisher="Show")
    concern = dict(source=interview, attribution="Guest", value="Concern",
                   chain=dict(stance="concern",speaker="Guest"))
    record = dict(source=dict(url="program",publisher="Lab"), statement="Enterprise Applications",
                  value="Enterprise Applications", perspective=dict(speaker="Guest",stance="characterization"))
    pages = [dict(first=first,last=last-1,facts=[concern]),
             dict(first=last,last=len(words)-1,facts=[record])]
    scene, beats = film.build(script, pack, "prints", dict(research_facts=pages))
    reaction = 29*30
    visible = [i for i in scene["items"] if i["f"][0] <= reaction < i["f"][1]]
    # The reaction stays live with its timed words; who is speaking and the claims stay in the record.
    assert not any(i.get("t") in ("Guest · Concern", "Voice · Guest") for i in visible)
    assert any(i.get("role") == "cap" for i in visible)
    assert sorted(p["first"] for p in beats["research_facts"]) == [first, last]
    final = round(words[last]["start"]*30)+3+15
    cameras = {key for key, asset in scene["assets"].items() if asset.get("path") == pack["take"]["path"]}
    assert any(i.get("pic") in cameras and i["f"][0] <= final < i["f"][1] for i in scene["items"])


def test_primary_example_keeps_the_guests_closing_concern(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['These machines still run the old software.', 'I worry about the next transition.'],
        'Guest', [(1, 'concern', 'The risk grew.')],
        dict(url="primary", publisher='IBM', supports='Some mainframe applications are refined over decades.'))


def test_process_label_belongs_to_the_security_step(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['There were a lot of compliance checks.', 'Then the security team reviewed who had access.', 'It went back to the owner.'],
        1, 'Access review')
