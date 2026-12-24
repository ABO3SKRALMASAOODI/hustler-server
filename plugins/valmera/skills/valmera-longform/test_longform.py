"""Workflow 4's tests: a synthetic long film baked end to end (no model, no network), the spoken-form merge, the script
checks. Run: $PY -m pytest -q test_longform.py"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "valmera-stories"))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "_shell"))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "_shell", "narrate"))


def _fixture(tmp, n_seg=24, words_per_seg=40):
    import design
    from PIL import Image
    chapters = [dict(id=f"c{k}", title=f"Part {k}", question=f"What happened in part {k}?", pace=("slow", "steady", "brisk")[k % 3]) for k in range(1, 6)]
    segs, words, t = [], [], 0.2
    names = ["Alpha Ship", "Bravo Port", "Charlie Engine"]
    for i in range(n_seg):
        ch = chapters[min(i * len(chapters) // n_seg, len(chapters) - 1)]["id"]
        say = " ".join(f"w{i}x{k}" for k in range(words_per_seg - 2)) + f" {names[i % 3].split()[0]} end{i}."
        beat = "hook" if i == 0 else "promise" if i == 1 else "turn" if i == n_seg * 2 // 3 else "setup"
        segs.append(dict(chapter=ch, say=say, beat=beat, pictures=[names[i % 3]], design=None, ticks=[], facts=[]))
        for k, w in enumerate(say.split()):
            words.append(dict(w=w, start=round(t, 3), end=round(t + 0.26, 3), seg=i, chunk=i))
            t += 0.31
        t += 0.6
    segs[3]["ticks"] = [dict(row="cash", to="$4,000", number=4000, word="end3.")]
    sc = dict(title="Synthetic", chapters=chapters, segments=segs, promise="By the end you will know why",
              ledger=dict(title="Ledger", rows=[dict(id="cash", label="CASH", start="$5,000", number=5000), dict(id="days", label="DAYS", start="0", number=0)]),
              close=dict(balance="Five thousand in, one canal out"))
    wj = os.path.join(tmp, "words.json")
    json.dump(dict(duration=round(t, 2), words=words), open(wj, "w"))
    pics = {}
    for k, n in enumerate(names):
        recs = []
        for j in range(3):
            p = os.path.join(tmp, f"p{k}{j}.jpg")
            Image.new("RGB", (1600 if j % 2 == 0 else 900, 1000 if j % 2 == 0 else 1300), (60 + 50 * k, 90, 120 + 30 * j)).save(p)
            recs.append(dict(name=n, path=p, w=1600 if j % 2 == 0 else 900, h=1000 if j % 2 == 0 else 1300, faces=[], title=f"{n} {j}"))
        pics[n] = recs
    d1 = design.timeline([dict(year=1881, label="start"), dict(year=1914, label="end")], os.path.join(tmp, "design", "d005_timeline.png"))
    d2 = design.document("A quote that stands on its page, word for word, in full.", "A page", "https://example.org/x", "word for word", 1900,
                         os.path.join(tmp, "design", "d009_document.png"))
    designs = {"5": dict(d1, kind="timeline", seg=5), "9": dict(d2, kind="document", seg=9)}
    sup = dict(sid="test", words=wj, pictures=pics, designs=designs, sounds={
        "tick_1": dict(file="tick_1.wav", peak_s=0.01, max_db=-3.0), "whoosh_soft_1": dict(file="whoosh_soft_1.wav", peak_s=0.3, max_db=-3.0),
        "whoosh_soft_2": dict(file="whoosh_soft_2.wav", peak_s=0.3, max_db=-3.0), "impact_1": dict(file="impact_1.wav", peak_s=0.05, max_db=-1.0),
        "shutter_2": dict(file="shutter_2.wav", peak_s=0.02, max_db=-3.0)})
    return sc, sup


def test_build_covers_every_frame_and_follows_pace(tmp_path):
    import film_long as L
    from scene import plan as SP
    sc, sup = _fixture(str(tmp_path))
    l1, beats = L.build(sc, sup)
    ok, why = SP.eligible(l1)
    assert ok, why
    dens = L.density(beats, sc)
    assert dens["longest_hold_s"] <= L.MAX_HOLD_S + 2.5, dens
    assert 1.2 <= dens["events_10s"] <= 4.5, dens
    taste = L.taste_check(l1, beats)
    assert taste["sounds"] <= taste["sounds_allowed"], taste
    assert [c["n"] for c in beats["chapters"]] == [1, 2, 3, 4, 5]
    assert l1["frame"] == [1920, 1080]


def test_spoken_merge_never_changes_a_heard_word():
    import spoken
    text, rep = spoken.merge("In 2005 the Rabbit cost $5,000 and Oswald's owner said no.",
                             "In two thousand five the rabbit cost five thousand dollars and Oswald owner said yes.")
    assert text == "In two thousand five the Rabbit cost five thousand dollars and Oswald's owner said no."
    assert rep["spoken_by_model"] == 2 and rep["model_changes_rejected"] == 2


def test_script_check_finds_digits_and_unbacked_figures():
    from wf4 import story
    dos = dict(facts=[dict(id="f1", quote="It cost 5,000 dollars in 1904.", url="https://x")])
    sc = dict(segments=[dict(say="It cost 5000 dollars.", facts=["f1"]), dict(say="nineteen oh four", facts=["f9"],
              design=dict(kind="number", print="$7,000", fact="f1"))], chapters=[dict(id="c1")])
    rep = story.check_script(sc, dos)
    assert not rep["ok"]
    assert not any("digits" in p for p in rep["problems"])       # the numeral is written out, never a refusal
    assert sc["segments"][0]["say"] == "It cost five thousand dollars."
    assert any("f9" in p for p in rep["problems"])
    assert rep["figures_unbacked"] == ["7000"]


def test_a_numeral_in_a_spoken_line_is_written_out_and_the_script_holds():
    """9 Dec 2026, run 12092205-1ec3d7: segment 45 said "Cytochrome P450" and the whole film stopped in the script
    stage. The line is kept, said as it is spoken; the printed design keeps its digits."""
    from wf4 import story
    dos = dict(runtime_words=1, facts=[dict(id="f1", quote="P450 enzymes; memory fell from 481 to 333 qubits.", url="https://x")])
    sc = dict(chapters=[dict(id="c1", turn="t"), dict(id="c2", turn="t")], segments=[
        dict(chapter="c1", beat="turn", say="Then the enzyme. Cytochrome P450 enzymes break down most human medicines.",
             facts=["f1"], emphasis=["P450"], design=dict(kind="number", print="481", fact="f1")),
        dict(chapter="c2", beat="turn", say="Teams of Gemini 4 agents found a 2.5x gain, from 481 to 333 qubits.", facts=["f1"])])
    rep = story.check_script(sc, dos)
    assert rep["ok"], rep["problems"]
    a, b = sc["segments"]
    assert a["say"] == "Then the enzyme. Cytochrome P four fifty enzymes break down most human medicines."
    assert a["emphasis"] == ["P four fifty"] and a["design"]["print"] == "481"
    assert b["say"] == ("Teams of Gemini four agents found a two point five times gain, from four hundred eighty-one to "
                        "three hundred thirty-three qubits.")
    assert len(rep["spoken"]) == 2


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))


def test_the_ideas_prompt_carries_the_owners_rule_not_a_subject_ban(monkeypatch):
    """Owner, 14 Nov 2026: never the exact same idea told the same way; a new angle or version of a subject is welcome."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("longform_story_under_test", os.path.join(HERE, "story.py"))
    story = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(story)
    seen = {}

    def ask_web(system, content, **kw):
        seen["content"] = content
        return '{"ideas": []}', {}
    monkeypatch.setattr(story.writer, "ask_web", ask_web)
    monkeypatch.setattr(story, "references", lambda: "")
    story.find_ideas(dict(id="the-ledger"), avoid=["Saving Skylab"], delivered="")
    assert "never repeat a subject" not in seen["content"] and "Saving Skylab" in seen["content"]
    assert "never the exact same idea told the same way" in seen["content"] and "new version of the same subject is welcome" in seen["content"]


def test_among_ideas_with_enough_footage_the_story_decides(tmp_path, monkeypatch):
    """16 Nov: up to four points of footage on a ten-point story scale let an archive-rich procedure beat a stronger story."""
    import wf4
    ideas = [dict(id="i1", title="Procedure with a big archive", strength=6, sources=[]),
             dict(id="i2", title="Story with a protagonist", strength=9, sources=[])]
    monkeypatch.setattr(wf4, "able_cards", lambda ctx: [dict(id="the-ledger")])
    monkeypatch.setattr(wf4, "ledger_rows", lambda ctx: [])
    monkeypatch.setattr(wf4.DL, "prompt_block", lambda w: "")
    monkeypatch.setattr(wf4.story, "find_ideas", lambda *a, **k: ([dict(i) for i in ideas], {}))
    clips = {"i1": 40, "i2": 12}
    monkeypatch.setattr(wf4, "probe", lambda i: dict(ok=True, covered=10, subjects=[1] * 10, clips=clips[i["id"]]))

    class Ctx:
        args, workflow, run_dir = {}, "wf4", tmp_path
        def log(self, *a):
            pass
    got = wf4.ideas(Ctx())["ideas"]
    assert got[0]["id"] == "i2"
    # footage still breaks a near tie
    ideas[0]["strength"] = 9
    Ctx.run_dir = tmp_path / "second-run"
    Ctx.run_dir.mkdir()
    assert wf4.ideas(Ctx())["ideas"][0]["id"] == "i1"


def test_cli_topic_reaches_both_screenplay_writers_after_checkpoint(tmp_path, monkeypatch):
    import archive_script
    import importlib.util
    import openai_budget
    import wf4
    from pathlib import Path

    topic = "Make a 12–20 minute documentary on the AI breakthroughs of November 2026."
    spec = importlib.util.spec_from_file_location("wf4_entry", Path(HERE) / "run.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    monkeypatch.setenv("OPENAI_API_KEY", "unused-test-key")
    monkeypatch.setattr(entry, "load", lambda name: wf4)
    monkeypatch.setattr(entry.shell, "load_workflow", entry.load)
    monkeypatch.setattr(openai_budget, "raise_if_stopped", lambda **kw: None)
    monkeypatch.setattr(entry.shell.chain, "use_sound_set", lambda: None)
    card = dict(id="ledger", name="Ledger", look="archive")
    pick = dict(style="ledger", title="A discovery", supply=dict(ok=True))
    monkeypatch.setattr(wf4, "ideas", lambda ctx: dict(ideas=[pick]))
    monkeypatch.setattr(wf4, "able_cards", lambda ctx: [card])
    root = tmp_path / "state"
    cli = [str(spec.origin), "--state-root", str(root)]
    monkeypatch.setattr(sys, "argv", cli + ["--topic", topic, "--args", '{"ear":false,"remake":true}',
                                            "--out", str(tmp_path / "out"), "--until", "ideas"])
    assert entry.main() == 0
    run, = (root / "work").iterdir()
    state = json.loads((run / "run.json").read_text())
    assert state["args"]["line"] == topic

    (run / "dossier.json").write_text(json.dumps(dict(dossier=dict(facts=[]), verify=dict(verified=25, total=25))))
    draft = dict(title="A discovery", chapters=[], segments=[dict(say="A discovery.", facts=[],
                 visual_beats=[dict(word_start=0, archive_ids=["v1"])])])
    prompts = {}
    def write(system, content, **kw):
        prompts[kw["what"]] = content
        return json.dumps(draft), {}

    monkeypatch.setattr(wf4.story.writer, "ask_web", write)
    monkeypatch.setattr(wf4.story, "check_script", lambda *a: dict(ok=True, words=1, segments=1, problems=[]))
    monkeypatch.setattr(sys, "argv", [cli[0], "run", *cli[1:], "--resume", run.name, "--until", "script"])
    assert entry.main() == 0
    script = json.loads((run / "script.json").read_text())
    ctx = entry.shell.Ctx(str(run), state, str(root))
    archive = Path(ctx.supply) / "archive-script"
    archive.mkdir(parents=True)
    (archive / "additional-facts.json").write_text('{"facts":[]}')
    def conform(system, content, **kw):
        prompts[kw["what"]] = content
        if kw["what"] == "WF4 conformed screenplay fact audit":
            return '{"faithful":true}', {}
        return json.dumps(dict(script=draft, why="fixture")), dict(stop="completed")

    monkeypatch.setattr(wf4.story.writer, "ask", conform)
    clip = dict(seconds=3, source=dict(title="Lab tape"))
    archive_script.propose(ctx, script, [dict(id="v1", usable=True, visible="equipment", form="video",
                                              real_moving_footage=True, clip=clip, limitations=[])])
    for stage in ("write", "WF4 archive-conformed screenplay"):
        assert topic in prompts[stage]
    assert wf4.story.production_brief(None) == ""


def test_ideas_resume_after_box_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import wf4

    ctx = SimpleNamespace(run_dir=tmp_path, state_root=tmp_path, args={}, workflow='wf4', log=lambda msg: None)
    monkeypatch.setattr(wf4, 'able_cards', lambda ctx: [dict(id='the-ledger')])
    monkeypatch.setattr(wf4.DL, 'prompt_block', lambda workflow: '')
    calls = []

    def research(*args, **kwargs):
        calls.append('writer')
        return [dict(title=t, strength=5) for t in ('one', 'two', 'three')], dict(web_searches=4)

    def probe(idea):
        title = idea['title']
        calls.append(title)
        if calls == ['writer', 'one', 'two']:
            raise ConnectionError('box disconnected')
        return dict(ok=True, covered=1, clips=1, subjects=[title])

    monkeypatch.setattr(wf4.story, 'find_ideas', research)
    monkeypatch.setattr(wf4, 'probe', probe)
    with pytest.raises(ConnectionError):
        wf4.ideas(ctx)
    result = wf4.ideas(ctx)
    assert calls == ['writer', 'one', 'two', 'two', 'three']
    assert result['source']['searches'] == 4
    assert [idea['supply']['subjects'] for idea in result['ideas']] == [['one'], ['two'], ['three']]
