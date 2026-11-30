"""The Netflix Prize display score, including the supers the recorded m03 proposed."""
from test_scene_fixture import check_account, check_display
import json
from types import SimpleNamespace

import wf1_short as wf
import wf1_coverage
from test_wf1_take import quiet_engines  # noqa: F401


PAPER = "https://www.cs.uic.edu/~liub/KDD-cup-2007/proceedings/The-Netflix-Prize-Bennett.pdf"
NETFLIX = "https://netflixtechblog.com/netflix-recommendations-beyond-the-5-stars-part-1-55838468f429"
UCSD = "https://jacobsschool.ucsd.edu/news/release/888?id=888"
INTERVIEW = "https://www.youtube.com/watch?v=1bR0gtecoHU"


def said_on_screen(scene, words, ids):
    """Every word of ids is readable while it is said: its caption, or a display word carrying it, on its mid frame."""
    for w in (words[i] for i in ids):
        at = round((w["start"]+w["end"])/2*30)+3
        token = w["w"].strip(".,“”").lower()
        assert any(i.get("k") == "word" and (i.get("role") == "cap" or not i.get("fact_type"))
                   and token in i["t"].lower() and i["f"][0] <= at < i["f"][1] for i in scene["items"]), w["w"]


def material(tmp_path):
    clauses = [
        (0, "Netflix started uh obviously in the Bay Area as DVDs that were mailed to you in an envelope and then you had this queue."),
        (6.1, "And it was critically important uh for people who don't know the Netflix prize."),
        (9.5, "This was in the 2008 2009 time period."),
        (14.5, "They put a million dollar prize out to any computer science team that can make the algorithm I think 10% better at predicting what movie you would give four or five stars to."),
        (25, "So they just took all their data, they released it, and then they got"),
        (31, "probably $50 million worth of work from computer scientists around the world."),
    ]
    words, lines = [], []
    for i, (start, clause) in enumerate(clauses):
        tokens = clause.split()
        end = clauses[i+1][0] if i+1 < len(clauses) else 38.14
        step = (end-start)/len(tokens)
        words.extend(dict(seg=i, w=w, start=start+j*step, end=start+(j+1)*step) for j,w in enumerate(tokens))
        lines.append(dict(i=i, text=clause))
    sources = [dict(url=PAPER, publisher="Bennett and Lanning", supports="Netflix released the dataset and launched the challenge in October 2006."),
               dict(url=NETFLIX, publisher="Netflix TechBlog", supports="Netflix announced the competition in 2006 and offered a $1 million grand prize."),
               dict(url=UCSD, publisher="UC San Diego", supports="Netflix awarded the $1 million grand prize in September 2009.")]
    pack = dict(words=dict(words=words, duration=38.14), lines=lines, ffmpeg="ffmpeg", work=str(tmp_path), pictures={}, footage=[],
                coverage=dict(contract=wf1_coverage.CONTRACT, windows=[], moves=[], words=words), take=dict(path="/take.mp4",dur=38.14,w=1920,h=1080,fps=30,faces=[]),
                referent_research=dict(references=[dict(referent="Netflix Prize", sources=sources)]))
    script = dict(title="$50 Million Worth of Work", direction="Calacanis estimates the value of the outside work.",
                  style=dict(id="window"), close_line=clauses[-1][1], segments=[dict(say=x["text"],pictures=[]) for x in lines])
    ctx = SimpleNamespace(supply=str(tmp_path), args=dict(source_url=INTERVIEW, channel="All-In Podcast", moment=dict(names=["Jason Calacanis"],why=script["direction"])))
    return ctx, script, pack


def writing(pack):
    words = pack["words"]["words"]
    starts = [next(i for i,w in enumerate(words) if w["seg"]==s) for s in range(6)]
    def ask(dev, first, last, args, facts):
        return dict(dev=dev, at=first, until=last, args=dict(args,facts=facts))
    date = [dict(source=PAPER, relation="Prize launched", value="October 2006"),
            dict(source=UCSD, relation="Prize awarded", value="September 2009")]
    prize = [dict(source=NETFLIX, relation="Grand prize", value="$1 million")]
    estimate = [dict(source=INTERVIEW, attribution="Jason Calacanis", qualifier="probably", value="$50 million", relation="worth of work")]
    return dict(asks=[ask("typewriter", starts[2], starts[3]-1, dict(t="2008–2009"), date),
                      ask("counter", starts[3], starts[3]+5, {"from":0,"to":1000000,"fmt":"${n}"}, prize),
                      ask("staircase", starts[5], starts[5]+5, dict(lines=["50","MILLION","DOLLARS"]), estimate)],
                display=[dict(seg=5,text="$50 million",role="payoff")],
                arc=[dict(seg=2,word="2008",year=2008)])


def test_netflix_prize_display_on_the_spoken_clock(tmp_path, monkeypatch, quiet_engines):
    ctx,script,pack = material(tmp_path)
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([], []))
    messages = []
    def write(system, content, **kwargs):
        messages.append(content)
        return json.dumps(writing(pack)), {}
    monkeypatch.setattr(wf, "_llm", lambda: SimpleNamespace(ask=write))
    d = wf.direction_of(ctx,script,pack)
    l1,b = wf.wf1_film.build(script,pack,"window",wf.film_direction(d))
    drawn = [w for w in l1["items"] if w.get("role")=="big"]
    expected_pages = [
        ["Prize launched", "October 2006", "Prize awarded", "September 2009", "Bennett and Lanning · UC San Diego"],
        ["Grand prize", "$1 million", "Netflix TechBlog"],
        ["Jason Calacanis", "probably $50 million", "worth of work", "All-In Podcast"],
    ]
    # The writer authored no viewer line: the three researched pages stay in the record and the speech keeps the frame.
    assert b.get("display_facts", []) == []
    assert len(b["research_facts"]) == len(expected_pages)
    assert not any(w["t"].casefold() in {"$1 million", "probably $50 million", "bennett and lanning · uc san diego"} for w in drawn)
    assert {f["source"]["url"] for row in b["research_facts"] for f in row["facts"]} == {PAPER,UCSD,NETFLIX}
    said_on_screen(l1, pack["words"]["words"], range(len(pack["words"]["words"])))
    assert all(v in str(messages[0]) for v in (PAPER,NETFLIX,UCSD,INTERVIEW,"Jason Calacanis"))


def test_counter_uses_the_sourced_change_and_keeps_a_fixed_quote_whole(tmp_path):
    from scene.palette import type as type_devices
    scene = dict(frame=[1080,1920], fps=30, dur_f=120, items=[], assets={}, voices={})
    direction = dict(dev="counter", at=dict(w=3), args={"from":3, "to":12})
    passed = wf.film_direction(dict(asks=[direction]))["director"]["asks"][0]
    patch = type_devices.counter(scene, str(tmp_path), dict(passed["args"], id="team", at=[20,90]))
    assert patch["log"]["from"] == "3" and patch["log"]["to"] == "12"
    assert patch["log"]["steps"] > 2


def test_reported_forecast_and_verified_original(tmp_path, monkeypatch):
    import net_fetch
    import wf1_context
    from pathlib import Path
    import wf1_display as display
    ctx, script, pack = material(tmp_path)
    original = "https://example.org/roadshow"
    claim = dict(start=3264.34, end=3270.5, speaker="Jason Calacanis", subject="Dario Amodei",
                 event="IPO roadshow", report="Amodei thought cures might come within a decade")
    script.update(window=[3264.34, 3292.66], claims=[claim])
    src = dict(url=original, publisher="Anthropic", supports="The IPO site hosted the presentation.")
    pack["referent_research"] = dict(references=[dict(sources=[src])])
    words = [dict(w=w, seg=0, t0=i*.25, t1=(i+1)*.25)
             for i,w in enumerate("Dario during the roadshow is saying cancer and Alzheimer's I believe will be gone in under 10 years".split())]
    ref, = pack["referent_research"]["references"]
    ref["claim_start"] = claim["start"]
    quote = "I think the trial could finish in five years."
    ref["selection"] = dict(source=original, words=quote)
    src["quotations"] = [dict(words=quote, speaker="Dario Amodei", event="IPO roadshow", locator="40:38")]
    def transcript(url, dest, **kw):
        Path(dest).write_text("<article>Dario Amodei · IPO roadshow · 40:38. "+quote+"</article>")
        return Path(dest).stat().st_size, url
    monkeypatch.setattr(net_fetch, "download", transcript)
    assert not display.editorial(ctx, script, pack)["claims"][0].get("primary_excerpt")
    wf1_context.read_quotations([ref], str(tmp_path))
    reported, = display.editorial(ctx, script, pack)["claims"]
    assert reported["speaker"] == "Jason Calacanis" and reported["report"] == claim["report"]
    assert reported["primary_excerpt"] == dict(source=original, quote=quote)
    ref["selection"]["words"] = "The trial will finish in five years."
    assert not display.editorial(ctx, script, pack)["claims"][0].get("primary_excerpt")


def test_different_estimates_retain_their_spoken_qualifications(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['They put it at a ten percent chance.', 'For me the risk is close to zero.'],
        'Interview guest', [(0, 'discussed_estimate', 'The other estimate was ten percent.'), (1, 'personal_estimate', 'The speaker put the risk close to zero.')],
        dict(url="primary", publisher='Review', supports='The estimates use different assumptions.'))


def test_retained_multi_fact_estimate_pages_keep_the_qualifications(tmp_path, monkeypatch, quiet_engines):
    _, script, pack = material(tmp_path)
    source = dict(url=INTERVIEW, publisher="All-In Podcast")
    base = dict(source=source, attribution="Jason Calacanis")
    facts = [dict(base, qualifier="The idea that there's", value="10% chance", relation="of mass deaths because of AI"),
             dict(base, qualifier="10% chance", value="7 billion people", relation="die in the scenario")]
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *args: ([], []))
    scene, beats = wf.wf1_film.build(script, pack, "prints", dict(research_facts=[dict(first=0, last=15, facts=facts)]))
    # Qualified estimates keep every qualification in the record; the timed speech captions keep the screen.
    assert beats["display_facts"] == [] and beats["research_facts"][0]["facts"] == facts
    assert not any(it.get("fact_type") for it in scene["items"])
    said_on_screen(scene, pack["words"]["words"], range(0, 16))


def test_comparison_evidence_keeps_the_scope_and_researches_only_the_demo(tmp_path, monkeypatch):
    import wf1_context
    import wf1_display
    import writer

    clauses = ["Their data might train the next model.", "The two partners previewed Claude in Excel.",
               "The demo edits a spreadsheet.", "Basically an Excel killer. They're killing Photoshop."]
    words = [dict(w=w, seg=s) for s, clause in enumerate(clauses) for w in clause.split()]
    for i, w in enumerate(words):
        w.update(start=i * .3, end=(i + 1) * .3)
    def span(s):
        ids = [i for i, w in enumerate(words) if w["seg"] == s]
        return dict(first=ids[0], last=ids[-1])

    opinion = dict(speaker="Jason Calacanis", stance="characterization",
                   report="He sees Anthropic challenging Excel and Photoshop.", **span(3))
    concern = dict(speaker=opinion["speaker"], stance="concern", report="Customer data might train future models.",
                   scope_question="Which commercial inputs and outputs are used by default?", **span(0))
    evidence = [dict(name="Provider policies", first=0, last=span(0)["last"]),
                dict(name="Microsoft partnership", **span(1)),
                dict(name="Claude Sheets", first=span(2)["first"], last=span(3)["last"])]
    answer = dict(speaker_claims=[dict(concern, first=2), opinion], windows=[dict(r, external=True, must_show=r["name"]) for r in evidence])
    prompts = []
    def direct(prompt, content, **kw):
        prompts.append(prompt)
        return json.dumps(answer), {}
    coverage = wf1_coverage.plan(words, "Partners and competitors", tmp_path,
                                 SimpleNamespace(ask=direct, json_block=json.loads),
                                 story=dict(episode_start=500,claims=[dict(speaker=concern["speaker"],subject=concern["speaker"],
                                            start=500,end=500+words[concern["last"]]["end"])]))
    # The coverage writer can request context across the entire spoken comparison.
    assert [w["name"] for w in coverage["windows"]] == [r["name"] for r in evidence]
    policies = [dict(url="policy-a",publisher="Anthropic",supports="Commercial data excluded by default."),
                dict(url="policy-b",publisher="OpenAI",supports="Business and API data excluded by default.")]
    scope = "Business data stays out of training by default."
    scoped = dict(scope_for=concern["first"],statement=scope,sources=policies)
    coverage["speaker_claims"] = [concern, opinion]
    ed = wf1_display.editorial(SimpleNamespace(args=dict(source_url=INTERVIEW)), {},
        dict(coverage=coverage,referent_research=dict(references=[scoped]),footage=[dict(clips=[
            dict(source=dict(url="demo",channel="Claude"),shows="Editing spreadsheet cells")])]))
    assert ed["sources"]["demo"]["supports"] == ["Editing spreadsheet cells"]
    assert ed["speaker_claims"][0]["scope_fact"] == dict(source="policy-a", also_sources=["policy-b"], statement=scope)
    assert ed["speaker_claims"][1] == opinion
    footage = [dict(i=0,clips=[dict(source={"url":"demo"})]),dict(i=1,clips=[dict(source={"url":"ignite"})]),
               dict(i=2,clips=[dict(source={"url":"blank"},dull=True)])]
    assert wf.photo_subjects(footage,{0:["Claude Sheets"],1:["Microsoft"],2:["Microsoft"],3:["Unseen"]}) == {"Microsoft","Unseen"}


def test_host_verdict_stays_on_its_own_words(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['The demo changes a spreadsheet.', 'Basically an Excel killer. They are killing Photoshop.'],
        'The host', [(1, 'characterization', 'Sees rivals to Excel and Photoshop.')],
        dict(url="primary", publisher='Demo publisher', supports='The demo edits spreadsheet cells.'))


def test_listing_announcement_and_market_moves_keep_their_own_cues(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['We will go public.', 'We are going to be public.', 'Stock is down and then the stock goes up.'],
        2, 'Price movement')


def test_interview_list_reveals_the_reference_on_its_clause(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['There are two things to look for.', 'The first tells you what the model got right.', 'The second tells you how much the mistake costs.'],
        2, 'Cost of error')


def test_holder_scenario_releases_to_the_alternative(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['Imagine a holder who sells some shares.', 'That holder could keep the remaining shares.', 'Then the price could go up or down.'],
        1, 'Retained shares')


def test_m20_verified_author_and_review_stay_in_the_record_and_the_sources(tmp_path, quiet_engines, monkeypatch):
    """Was "own their reading intervals" (d186ca1a, 24 Nov). Under the 26 Nov research-record contract (e62a49a8,
    c4751332, af163864) a verified excerpt with no viewer line is research: the live speaker and captions keep the
    frame, and the excerpt, its author, date and URL reach the delivered sources from the record."""
    import wf1_display as display
    import podcast
    ctx, script, pack = material(tmp_path)
    essay = "I believe that AI could cure most major diseases in the next 5–10 years"
    review = "The FDA review team has 30 days to review the original IND submission."
    def source(url, author, title, date, words, locator):
        return dict(url=url, publisher=author, publication_date=date, quotations=[
            dict(speaker=author, event=title, locator=locator, words=words, url=url, sha256="verified")])
    author = source("essay", "Dario Amodei", "We Must Pace the Frontier", "September 2026", essay, "Opening")
    fda = source("fda", "FDA", "Step 3: Clinical Research", None, review, "Approval")
    script.update(window=[0,38.14], source_url=INTERVIEW, claims=[
        dict(start=0,end=6.1,stance="discussed_estimate",speaker="Jason Calacanis",subject="Dario Amodei",
             report="Could cancer be cured in a decade?",event="November roadshow")])
    concern = dict(first=42,last=57,speaker="Ali Ghodsi",stance="concern",report="Testing takes care.",
                   scope_question="What does FDA review?")
    pack["coverage"]["speaker_claims"] = [concern]
    pack["referent_research"] = dict(references=[dict(claim_start=0,sources=[author]),
        dict(scope_for=42,statement="FDA reviews the initial application.",sources=[fda])])
    monkeypatch.setattr(wf, "_llm", lambda: SimpleNamespace(ask=lambda *a,**kw: ("{}", {})))
    monkeypatch.setattr(wf1_coverage,"speaker_moves",lambda *a:([],[]))
    direction = wf.film_direction(wf.direction_of(ctx, script, pack))
    scene, beats = wf.wf1_film.build(script, pack, "prints", direction)
    assert not any(i.get("fact_type") for i in scene["items"])
    research = beats["research_facts"]
    quotes = {f["source"]["url"]:f["excerpt"]["words"] for row in research for f in row["facts"] if "excerpt" in f}
    assert quotes == {"essay":essay, "fda":review}
    report = podcast._sources_md("episode", [dict(n=1,title="Forecast",style="prints",film=dict(
        source=dict(source_url=INTERVIEW),window=[0,38.14],checks=dict(podcast=dict(research_facts=research)) ))])
    for value in (essay, review, "Dario Amodei", "September 2026", "FDA", concern["report"]):
        assert value in report


def test_checkpoint_extracts_missing_forecast_from_author_page_and_keeps_scope(tmp_path, monkeypatch):
    import wf1_context
    import wf1_display
    import writer
    ctx, script, pack = material(tmp_path)
    script["claims"] = [dict(start=0,end=6,speaker="Host",subject="Author",report="The host asks about a forecast.")]
    pack["coverage"]["speaker_claims"] = [dict(first=42,last=57,speaker="Guest",stance="concern",
                                                scope_question="What is reviewed?",report="The guest raises a concern.")]
    scoped = dict(scope_for=42,statement="The regulator reviews the filing.",sources=[dict(url="scope",publisher="Agency",
        quotations=[dict(speaker="Agency",event="Guide",locator="Review",words="We review the filing.",url="scope",sha256="retained")])])
    article = dict(url="essay",author="Author",publication_date="2026",publisher="Author",supports="The author's forecast.")
    pack["referent_research"] = dict(references=[scoped,dict(sources=[article])])
    passage = "I believe the work could take five years."
    monkeypatch.setattr(wf1_context,"original_passages",lambda url, work: ([passage],url,"checked"))
    def extract(system, content, **options):
        data = json.loads(content)
        assert not data["scope_checks"] and options["searches"] == 0
        assert any(s.get("primary_text")==passage for s in data["existing_sources"])
        return json.dumps([dict(claim_start=0,sources=[dict(article,quotations=[
            dict(speaker="Author",event="Essay",locator="Opening",words=passage)])])]), {}
    monkeypatch.setattr(writer,"ask_openai",extract)
    llm = SimpleNamespace(openai_key=lambda:None,json_block=json.loads)
    assert wf1_context.complete_editorial(ctx,script,pack,llm)
    evidence = wf1_display.editorial(ctx,script,pack)
    assert evidence["claims"][0]["primary_excerpt"]["quote"] == passage
    assert evidence["speaker_claims"][0]["scope_fact"]["excerpt"]["sha256"] == "retained"
    assert not wf1_context.complete_editorial(ctx,script,pack,llm)


def test_m21_heard_estimate_and_earlier_demo_share_the_scene(tmp_path, quiet_engines, monkeypatch):
    import wf1_alignment as alignment
    import wf1_display as display
    import wf1_source_frame as source
    from PIL import Image
    from scene import text_layout
    from scene.palette import kit
    from test_wf1_take import _sup

    pack = _sup(tmp_path, [])
    words = pack["coverage"]["words"]
    for row,token in zip(words, "GDP might take decades if we cannot record meetings how could it do what Genie showed us then".split(), strict=True):
        row["w"] = token
    speaker = "The guest"
    claim = dict(start=100.,end=101.45,speaker=speaker,subject=speaker,stance="personal_estimate",
                 report="Economic output could change over about a decade.")
    script = dict(window=[100.,107.], claims=[claim], source="episode", source_url=INTERVIEW,
                  source_credit="All-In", hook_line="GDP might take decades", close_line="showed us then",
                  segments=[dict(say=" ".join(w["w"] for w in words if w["seg"]==s),pictures=[]) for s in (0,1)])
    heard = [dict(w=w["w"],t0=w["start"],t1=w["end"]) for w in words]
    heard[-1].update(t0=8.1,t1=8.4)
    idx = dict(video=dict(duration=9),words=heard,sentences=[dict(id="s1",wi0=0,wi1=17,t0=.1,t1=6.5,text="")],shots=[])
    (tmp_path/"source.mp4").write_bytes(b"take")
    answer = dict(first=0,last=17, claim_edits=[dict(claim=0,first=3,last=3,report="Economic output could change over {heard}.")])
    llm = SimpleNamespace(ask=lambda *a,**k:(json.dumps(answer),{}),json_block=json.loads)
    ctx = SimpleNamespace(run_dir=str(tmp_path),supply=str(tmp_path),args=dict(source_url=INTERVIEW,channel="All-In"))
    def cut(ctx,src,start,end,out,**kw):
        from pathlib import Path
        assert 100 <= start < 100.1
        Path(out).write_bytes(b"cut")
    chain = SimpleNamespace(cut=cut,brand=SimpleNamespace(probe=lambda _:dict(dur=7)),shots_of=lambda *a:[])
    alignment.reconcile(ctx,script,idx,[],llm,chain)
    assert claim["heard"] == "decades" and claim["report"].endswith("over decades.")

    excerpt = dict(excerpt=[15.,30.],transcript=["[15–30] Compare the survey scores."],url=INTERVIEW,publisher="All-In",
        views=[dict(time_s=21.5,box=[.3,.4,.7,.6],title="Genie compares anonymous survey scores")])
    Image.new("RGB",(1920,1080)).save(tmp_path/"episode-21.500.png")
    callback = dict(first=9,last=17,view=0,action="Genie compared survey scores.",question="How could AI analyze a meeting it cannot hear?")
    pack["coverage"].update(story=dict(callback=excerpt),callback=callback,speaker_claims=[
        dict(first=4,last=17,stance="concern",speaker=speaker,report="The AI lacks meeting context.")])
    source.place_callback("episode",pack["coverage"],tmp_path,"ffmpeg")
    direction = dict()
    monkeypatch.setattr(wf1_coverage,"speaker_moves",lambda *a:([],[]))
    scene,beats = wf.wf1_film.build(script,pack,"window",dict(direction,coverage_final=True))
    evidence, = beats["pictures"]
    assert evidence["source_evidence"]["time_s"] == 21.5 and evidence["f"][1] == beats["dur_f"]
    assert evidence["source_crop"] == excerpt["views"][0]["box"]
    assert not any(i.get("t") == callback["question"] for i in scene["items"])
    # Accented captions crossing from the face to the evidence retain one fitted size.
    caption = dict(k="word",id="cue",chunk=1,role="cap",f=[0,4],t="the organization-specific context",
                   v="cap",x=.5,y=.86,align="c",ink="#ffffff",s=1.1)
    scene.update(items=[caption], frame=[1080,1920])
    scene["voices"]["cap"].update(px=115)
    text_layout.resolve(scene)
    for frame in range(4):
        box = kit.item_box(caption,scene["voices"],1080,1920,frame)
        assert .029 <= box[0] and box[2] <= .971


def test_earlier_demonstration_does_not_cover_the_current_payoff(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['We saw the original demonstration last week.', 'So what happens when the meeting was never recorded?'],
        0, 'Earlier demonstration')


def test_warning_lands_on_the_decision(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['There are several options here.', 'We need to decide whether to proceed.', 'The warning came before we signed.'],
        1, 'Launch decision')


def test_source_models_label_ends_before_the_guests_conclusion(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['First they run the tests.', 'The model uses those results to determine timing.', 'I would still proceed.'],
        1, 'Conditional model')


def test_one_feedback_definition_covers_the_requested_clause(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['One example comes from earlier work.', 'Let us define feedback in this model.', 'Then we see how the results feed back.'],
        1, 'Feedback loop')


def test_case_reading_reuses_literal_on_its_addressed_window(tmp_path, monkeypatch):
    import wf1_documents as docs
    from PIL import Image
    url = "https://www.mercor.com/blog/expert-data-drives-model-performance/"
    words = "874 expert-labeled tasks"
    source = dict(url=url, publisher="Mercor", publication_date="2026-01-23",
                  quotations=[dict(words=words, sha256="digest", speaker="Mercor", event="Expert data", locator="Results")])
    ref = dict(windows=[0], sources=[source], case_reading=dict(source=url, words=words,
               statement="Experts supplied tasks for post-training."))
    pack = dict(coverage=dict(windows=[dict(name="Expert work"), dict(name="Facility")]), pictures={}, credits=[],
                referent_research=dict(references=[ref]))
    calls = []
    def capture(url, folder, cached, words, focus):
        calls.append(url)
        from pathlib import Path
        Path(folder, "original.html").write_text(words)
        im = Image.new("RGB", (610, 130), "white")
        im.info["selected_words"] = words
        return [im]
    monkeypatch.setattr(docs, "webpage", capture)
    assert docs.linked_examples(pack, tmp_path) == 1
    window, other = pack["coverage"]["windows"]
    rec, = pack["pictures"]["Expert work"]
    assert window["reuse_excerpt"]["path"] == rec["path"] and window["single_action"]
    assert window["example"]["statement"] == ref["case_reading"]["statement"]
    assert rec["document"]["words"] == words and rec["page"] == url
    assert "example" not in other
    window.pop("reuse_excerpt")
    assert docs.linked_examples(pack, tmp_path) == 1
    assert calls == [url] and len(pack["credits"]) == 1


def test_callback_identifies_the_referent_on_its_own_words(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['The price of a model goes down.', 'We are getting into this loop.', 'The result can be surprising.'],
        1, 'Cheaper models')

def test_empty_video_provider_still_searches_the_authored_depiction():
    windows = [dict(name="Headquarters", must_show="the actual factory exterior",
                    video_searches=["factory opening ceremony"])]
    [request] = wf.photo_requests(windows, [0], [], {}, [])
    assert request["name"] == "Headquarters"
    assert request["searches"] == ["Headquarters", "the actual factory exterior", "factory opening ceremony"]
    assert wf.photo_requests(windows, [], [], {}, []) == []


def test_the_photo_libraries_search_the_name_and_depiction_before_youtube_phrases():
    """Commons and Openverse keep three searches and Openverse reads the first: the name and the authored depiction
    hold those slots, never the YouTube phrases that find no photographs."""
    windows = [dict(name="Ingenuity", must_show="NASA's Ingenuity helicopter on Mars",
                    video_searches=["Ingenuity first flight NASA JPL livestream", "Ingenuity helicopter flight footage Jezero",
                                    "Ingenuity Mars helicopter test", "Ingenuity rotor spin up"])]
    [request] = wf.photo_requests(windows, [0], [], {}, [])
    assert request["searches"][:2] == ["Ingenuity", "NASA's Ingenuity helicopter on Mars"]
    assert request["searches"][2:] == windows[0]["video_searches"]

def test_only_authored_viewer_copy_or_a_designed_illustration_reaches_type():
    from wf1_display import viewer_text
    words = [dict(seg=0)] * 6
    fact = dict(first=1, last=4, facts=[dict(value="Internal sourcing note")])
    authored = dict(first=1, last=4, text="One tender per year")
    assert viewer_text([fact, authored], words) == [dict(authored, seg=0)]


def test_a_research_note_leaves_every_spoken_word_visible(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['One real win.'],
        'Guest', [(0, 'personal_estimate', 'Personal estimate.')],
        dict(url="primary", publisher='Editorial notes', supports='The speaker estimated the result.'))


def test_viewer_line_releases_the_caption_seat(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['Netflix started by sending DVDs in the mail.', 'They opened a competition a few years later.', 'The grand prize was a million dollars.'],
        1, 'Launched in 2006')


def test_viewer_line_on_a_claim_lands_after_the_lead_in(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['They planned to stay private.', 'They tried to arrange a tender every year.', 'That gave employees another option.'],
        1, 'Annual tender')


def test_queue_label_appears_before_the_prize(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['They used to send us DVDs by mail.', 'We kept the next film in a queue.', 'Then came the competition.'],
        1, 'The queue')


def test_contest_record_keeps_the_citation_off_the_screen(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['It was open to any team.', 'They needed ten percent better predictions.'],
        'Guest', [(1, 'observation', 'The improvement was relative to the baseline.')],
        dict(url="primary", publisher='Contest rules', supports='The competition sought a ten percent improvement.'))
