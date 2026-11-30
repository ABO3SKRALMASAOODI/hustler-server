from test_scene_fixture import check_account
import json
from types import SimpleNamespace

import wf1_alignment as alignment
import wf1_coverage as coverage
from test_wf1_take import quiet_engines  # noqa: F401


def test_qualified_hook_and_founding_record_keep_their_origins(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['It may have been the largest lab.', 'Then we went looking for users.'],
        'Founder', [(0, 'personal_estimate', 'The lab may have been the largest.')],
        dict(url="primary", publisher='Company archive', supports='The company was founded in 2013.'))


def test_heard_resolution_can_precede_a_complete_aside():
    words = [dict(w=str(i),t0=i+.1,t1=i+.6) for i in range(32)]
    idx = dict(words=words,video=dict(duration=32.),sentences=[dict(wi0=0,wi1=31)])
    content = dict(window_start=150,source_captions=[],names=[],hook="0",close="31")
    for aligned in (False, True):
        out, _, keep, _ = alignment.apply_decision(idx,content,dict(first=0,last=25,close_first=21),aligned)
        assert not keep and [w["w"] for w in out["words"]] == [str(i) for i in range(26)]


def test_checked_excerpt_returns_on_another_clause_only_by_editorial_selection(tmp_path):
    rec = dict(path=str(tmp_path/"paper.jpg"),page="original",shows="Research diagram",
               document=dict(sha256="paper",page=3,box=[0,0,1,1]))
    windows = [dict(first=i,last=i,t0=i*2,t1=(i+1)*2,name=n,must_show=n,say=n)
               for i,n in enumerate(("Lab research","Its mechanism","Founding record"))]
    rec_path = tmp_path/"paper.jpg"
    rec_path.write_bytes(b"checked page pixels")
    import hashlib
    digest = hashlib.sha256(rec_path.read_bytes()).hexdigest()
    windows[1]["reuse_excerpt"] = dict(path=rec["path"],sha256=digest)
    data = dict(windows=windows)
    rows = coverage.proposals(data,{},{"Lab research":[rec]})
    assert [(r[4]["window"],r[4]["path"]) for r in rows] == [(0,rec["path"]),(1,rec["path"])]
    assert rows[1][4]["clause"] == "Its mechanism"
    assert len(coverage.proposals(data,{},{"Lab research":[rec]},rejected={(1,rec["path"])})) == 1


def test_refill_reuses_a_catalogued_document_and_keeps_the_new_event_open(tmp_path,monkeypatch):
    import wf1_short as wf

    paper = tmp_path/"paper.jpg"
    paper.write_bytes(b"issued figure")
    pack = dict(coverage=dict(windows=[
        dict(name="Mechanism",say="How the method worked",t0=0,t1=2,must_show="Original method"),
        dict(name="Opening",say="The office opened",t0=2,t1=4,must_show="Actual opening")]),
        footage=[], pictures={"Paper":[dict(path=str(paper),document={"page":1},page="paper",shows="Method diagram")]},
        referent_research={"references":[]})
    (tmp_path/"pack.json").write_text(json.dumps(dict(pack=pack)))
    def direct(system,payload,**kwargs):
        data = json.loads(payload)
        item, = data["research"]["excerpts"]
        assert item["shows"] == "Method diagram"
        return json.dumps(dict(windows=[dict(w,**({"reuse_id":item["id"]} if w["i"]==0 else {}))
                                        for w in data["windows"]])), {}
    monkeypatch.setattr(wf,"_llm",lambda:SimpleNamespace(ask=direct,json_block=json.loads))
    missing = []
    monkeypatch.setattr(wf,"motion_research",lambda ctx,pack,shortage:missing.extend(shortage["missing_windows"]) or True)
    wf.refill(SimpleNamespace(supply=str(tmp_path),log=lambda _:None),{},pack,
              dict(weak_windows=[0,1],missing_windows=[0,1],real_seconds=0))
    assert pack["coverage"]["windows"][0]["reuse_excerpt"]["path"] == str(paper)
    assert missing == [1]


def test_contemporary_publication_and_spoken_memory_keep_their_credits(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['Wider adoption was difficult.', 'We went looking for the teams using it.'],
        'Founder', [(0, 'recollection', 'Adoption was difficult.')],
        dict(url="primary", publisher='Lab archive', supports='Some teams used the software in production.'))
