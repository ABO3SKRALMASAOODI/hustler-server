"""Compose a small recorded interview with an authored direction and an offline source bank."""
import json
from types import SimpleNamespace

import wf1_short as workflow
from test_wf1_take import _sup


def interview(tmp_path, monkeypatch, clauses, *, speaker="Guest", reports=(), sources=(), displays=(), direction=None):
    words = []
    lines = []
    for seg, clause in enumerate(clauses):
        lines.append(dict(i=seg, text=clause))
        for token in clause.split():
            start = len(words) * .42
            words.append(dict(w=token, seg=seg, start=start, end=start + .4))
    duration = words[-1]["end"] + .4
    pack = _sup(tmp_path, [dict(t0=0, t1=duration, faces=[])])
    pack.update(words=dict(words=words, duration=duration), lines=lines,
                referent_research=dict(references=[dict(sources=sources)]))
    pack["take"]["dur"] = duration
    claims = []
    for seg, stance, report in reports:
        ids = [i for i, w in enumerate(words) if w["seg"] == seg]
        claims.append(dict(first=ids[0], last=ids[-1], speaker=speaker, stance=stance, report=report))
    import wf1_coverage
    pack["coverage"].update(contract=wf1_coverage.CONTRACT, words=words, speaker_claims=claims)
    ctx = SimpleNamespace(supply=str(tmp_path), args=dict(source_url="episode", channel="Interview",
                                                          moment=dict(names=[speaker])))
    script = dict(title=clauses[0], segments=[dict(say=c) for c in clauses])
    answer = dict(direction or {}, viewer_text=list(displays))
    monkeypatch.setattr(workflow, "_llm", lambda: SimpleNamespace(ask=lambda *a, **k: (json.dumps(answer), {})))
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a, **k: ([], []))
    authored = workflow.direction_of(ctx, script, pack)
    scene, beats = workflow.wf1_film.build(script, pack, "prints", workflow.film_direction(authored))
    return scene, beats, words


def check_account(tmp_path, monkeypatch, clauses, speaker, reports, source):
    """Check the delivered scene and source record together. Every spoken word keeps its cue."""
    from test_wf1_display_facts import said_on_screen
    scene, beats, words = interview(tmp_path, monkeypatch, clauses, speaker=speaker,
                                    reports=reports, sources=[source])
    facts = [fact for row in beats["research_facts"] for fact in row["facts"]]
    published, = [fact for fact in facts if fact["source"]["url"] == source["url"]]
    assert published["source"]["publisher"] == source["publisher"]
    assert published["statement"] == source["supports"]
    accounts = [row for row in beats["research_facts"] if "first" in row]
    assert len(accounts) == len(reports)
    for row, (seg, stance, report) in zip(accounts, reports):
        ids = [i for i, w in enumerate(words) if w["seg"] == seg]
        assert (row["first"], row["last"]) == (ids[0], ids[-1])
        fact, = row["facts"]
        assert (fact["source"]["url"], fact["attribution"], fact["value"]) == ("episode", speaker, report)
        assert fact["chain"]["stance"] == stance
    assert not beats["display"]
    said_on_screen(scene, words, range(len(words)))
    printed = " ".join(i["t"] for i in scene["items"] if i.get("k") == "word" and i.get("role") != "cap")
    assert source["supports"] not in printed and source["publisher"] not in printed


def check_display(tmp_path, monkeypatch, clauses, segment, text):
    """Only the addressed sentence yields its caption seat to the authored copy."""
    from test_wf1_display_facts import said_on_screen
    first = sum(len(line.split()) for line in clauses[:segment])
    last = first + len(clauses[segment].split()) - 1
    row = dict(first=first, last=last, text=text)
    scene, beats, words = interview(tmp_path, monkeypatch, clauses, displays=[row])
    start = round(words[first]["start"] * 30) + 3
    end = round(words[last]["end"] * 30) + 3
    assert beats["display"] == [dict(f=[start, end], text=text)]
    ink = [i for i in scene["items"] if i.get("k") == "word" and i.get("role") != "cap"
           and start <= i["f"][0] < i["f"][1] <= end]
    ink.sort(key=lambda i: i["y"][-1] if isinstance(i["y"], list) else i["y"])
    assert " ".join(i["t"] for i in ink).casefold() == text.casefold()
    captions = [i for i in scene["items"] if i.get("role") == "cap"]
    assert not any(i["f"][0] < end and start < i["f"][1] for i in captions)
    said_on_screen(scene, words, [i for i in range(len(words)) if not first <= i <= last])
