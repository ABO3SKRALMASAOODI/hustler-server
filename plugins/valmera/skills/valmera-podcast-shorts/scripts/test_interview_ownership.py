from test_scene_fixture import check_account, check_display
from test_wf1_take import quiet_engines
from podcast import _sources_md


def test_research_summary_keeps_its_own_publisher(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['Some money was left unused.'],
        'Founder', [(0, 'recollection', 'We left some unused.')],
        dict(url="primary", publisher='Release editor', supports='The editor could not find figures.'))


def test_definition_only_occupies_its_first_use(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['It went into our CRM before the visit.', 'We checked the CRM again that afternoon.'],
        0, 'Customer records')


def test_source_package_includes_the_exact_document_item_and_interview_reading():
    pic=dict(f=[3,57],document=dict(url="release",page=1,publication="Issuer, December 2024",words="Exact selected sentence."))
    chain=dict(stance="recollection",report="We left some unused.",speaker="CEO",interview="episode")
    film=dict(window=[30,45],source=dict(source_url="episode"),checks=dict(podcast=dict(sources=[pic],
              display_facts=[dict(first=12,last=15,f=[180,220],facts=[dict(chain=chain,value=chain["report"])])])))
    report=_sources_md("Show", [dict(n=1,title="Tender",style="Window",film=film)])
    assert "Exact selected sentence." in report
    assert "CEO | We left some unused. | episode" in report


def test_selected_financing_record_and_recollection_stay_distinct(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['That was my impression.', 'Some of the funds were unused.'],
        'Founder', [(0, 'recollection', 'That was my impression.')],
        dict(url="primary", publisher='Issuer', supports='Employees received liquidity in the tender.'))


def test_two_parts_of_a_recollection_keep_their_word_ranges(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['We had set some money aside.', 'Some of it was unused.'],
        'Founder', [(0, 'recollection', 'Budget set aside.'), (1, 'recollection', 'Some unused.')],
        dict(url="primary", publisher='Release editor', supports='No amount was disclosed.'))


def test_checked_window_selects_its_release_sentence_without_another_search(tmp_path, monkeypatch):
    import hashlib
    from PIL import Image
    import wf1_documents as docs
    quote="This capital is expected to provide employee liquidity."
    url="https://issuer.example/release"
    other=dict(url="https://issuer.example/profile",quotations=[dict(words="A listing is an option.",sha256="profile")])
    src=dict(url=url,publication_date="17 Dec 2024",quotations=[dict(words=quote,sha256="release",speaker="Issuer",event="Financing")])
    ref=dict(windows=[2],sources=[other,src],record=dict(source=url,words=quote,heading="Financing",event_date="2024"))
    window=dict(i=2,name="Issuer",say="We arrange our own tenders.",must_show=quote,
                context=dict(primary_research=dict(references=[ref])))
    def webpage(actual_url,folder,cached,words,focus):
        assert actual_url==url and words==quote
        from pathlib import Path
        Path(folder,"original.html").write_text(quote)
        image=Image.new("RGB",(512,100))
        image.info["selected_words"]=words
        return [image]
    monkeypatch.setattr(docs,"webpage",webpage)
    result=docs.acquire([window],str(tmp_path),None)
    picture,=result["pictures"]["Issuer"]
    assert picture["document"]["sha256"]==hashlib.sha256(quote.encode()).hexdigest()
    assert picture["document"]["words"]==quote and picture["page"]==url
    assert len(result["credits"])==1 and result["spend"]==[]
