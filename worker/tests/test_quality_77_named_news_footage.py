"""#77 #3672 (p6942, p6944, p6945, 26 Dec 2026): a brief that named twelve dated news events got
no news footage. Its ledger was lost to one faulty model answer (so nothing was searched and no ask
was checked), the filmed events were never searched as news, a 13-moment source_broll call was
refused, and the finishing note said "finish now" with the main ask open."""
import json
from types import SimpleNamespace as NS

import finishing_review
import llm
import required_broll
from score import asks
from schemas import canvas_edl
from tools_ext import broll_tools

# The second record_ask_ledger answer of job 147093 (llm_calls 58852), as the model sent it.
BROKEN_ASKS = ('[{"id":"a1","devices":[],"said":"Edit my uploaded video completely.","want":"A finished '
               'documentary edit.","kind":"film","pass":"A rendered MP4 preview exists and plays the full '
               'narration in its original order, with the edit applied throughout.","otherwise":"Keep the '
               "speaker visible if verified footage is unavailable.','devices':[]}]")

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["lang", "asks"],
          "properties": {"lang": {"type": "string"},
                         "asks": {"type": "array", "items": {"type": "object", "properties": {
                             "id": {"type": "string"}, "otherwise": {"type": "string"},
                             "devices": {"type": "array", "items": {"type": "string"}}}}}}}


def _resp(arguments, finish="tool_calls", name="record_ask_ledger"):
    return NS(usage=None, choices=[NS(message=NS(tool_calls=[NS(function=NS(name=name, arguments=arguments))]),
                                      finish_reason=finish)])


def _ctx():
    return NS(llm_client=None, agent_model="claude-haiku-5-5")


def test_a_json_string_broken_by_a_quote_tail_is_closed_and_read(monkeypatch):
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    monkeypatch.setattr(llm, "create_with_dialect",
                        lambda *a, **k: _resp(json.dumps({"lang": "tr", "asks": BROKEN_ASKS})))
    value, _ = asks._call(_ctx(), "record_ask_ledger", SCHEMA, "s", "c")
    assert isinstance(value["asks"], list) and value["asks"][0]["id"] == "a1"
    assert value["asks"][0]["otherwise"] == "Keep the speaker visible if verified footage is unavailable."


def test_an_answer_cut_at_its_token_limit_is_asked_again_with_more_room(monkeypatch):
    budgets = []
    answers = [_resp('{"lang": "tr"}', finish="length"), _resp('{"lang": "tr", "asks": [{"id": "a1"}]}')]

    def create(client, model, messages, max_tokens=None, **k):
        budgets.append(max_tokens)
        return answers.pop(0)
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    monkeypatch.setattr(llm, "create_with_dialect", create)
    value, _ = asks._call(_ctx(), "record_ask_ledger", SCHEMA, "s", "c", max_tokens=8000)
    assert budgets == [8000, 16000]
    assert value["asks"] == [{"id": "a1"}]


def test_a_dropped_connection_is_sent_again(monkeypatch):
    class APIConnectionError(Exception):
        pass
    calls = []

    def create(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise APIConnectionError("Connection error.")
        return _resp('{"lang": "en", "asks": []}')
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    monkeypatch.setattr(llm, "create_with_dialect", create)
    monkeypatch.setattr(asks.time, "sleep", lambda s: None)
    value, _ = asks._call(_ctx(), "record_ask_ledger", SCHEMA, "s", "c")
    assert len(calls) == 2 and value["asks"] == []


def test_a_missing_required_field_is_asked_for_once(monkeypatch):
    seen = []
    answers = [_resp('{"lang": "tr"}'), _resp('{"lang": "tr", "asks": [{"id": "a1"}]}')]

    def create(client, model, messages, **k):
        seen.append(messages[-1]["content"])
        return answers.pop(0)
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    monkeypatch.setattr(llm, "create_with_dialect", create)
    value, _ = asks._call(_ctx(), "record_ask_ledger", SCHEMA, "s", "c")
    assert value["asks"] == [{"id": "a1"}]
    assert "missing: asks" in seen[1]


def test_filmed_events_are_searched_as_news_footage_before_the_first_move(monkeypatch, tmp_path):
    import agent_tools
    import broll_source
    import song_find
    searched = []
    monkeypatch.setattr(song_find, "footage_available", lambda: True)
    monkeypatch.setattr(song_find, "footage_allowed_for", lambda uid: True)
    monkeypatch.setattr(agent_tools, "_search_named_youtube",
                        lambda ctx, q, mode: searched.append((q, mode)) or [
                            {"url": "https://www.youtube.com/watch?v=soma", "title": "Soma maden faciası",
                             "uploader": "BBC News Türkçe", "duration_s": 95}])
    monkeypatch.setattr(broll_source, "search_named", lambda subject, **kw: ([], []))
    monkeypatch.setattr(broll_source, "check_named", lambda subject, hits, **kw: ([], [], 0))
    monkeypatch.setattr(asks, "_call", lambda *a, **k: ({"subject_name": "x", "queries": []}, {}))
    monkeypatch.setattr(agent_tools, "_remember_search_hits", lambda *a, **kw: None)
    soma = {"id": "picture1", "subject": "Soma maden kurtarma", "query": "Soma maden faciası 2014 haber",
            "must_show": "Soma rescue", "source_words": [], "filmed": True}
    portrait = {"id": "picture2", "subject": "Mahmut Işıldak", "query": "Mahmut Işıldak",
                "must_show": "his face", "source_words": [], "filmed": False}
    ctx = NS(workdir=str(tmp_path), stock_results={}, job={"user_id": 4009},
             index={"video": {"width": 3840, "height": 2160}},
             latest_edl=lambda: {"json": {"frame": {"ratio": "9:16"}}})
    note = required_broll.supply(ctx, {"required_pictures": [soma, portrait]})
    assert searched == [("Soma maden faciası 2014 haber", "footage")]
    assert "https://www.youtube.com/watch?v=soma" in note and "BBC News Türkçe" in note
    assert "fetch_url" in note
    assert soma["footage_search"]["links"][0]["url"].endswith("soma")
    assert "footage_search" not in portrait


def test_the_subject_reading_asks_whether_each_subject_was_filmed(monkeypatch):
    schemas = {}

    def record(ctx, name, schema, system, content, **kw):
        schemas[name] = schema
        if name == "identify_picture_subjects":
            return {"pictures": [{"subject": "Soma", "must_show": "rescue", "query": "Soma 2014",
                                  "filmed": True}], "spoken_categories": []}, {}
        return {"pictures": [{"picture_id": 0, "word_ids": [], "spoken_forms": []}]}, {}
    monkeypatch.setattr(asks, "_call", record)
    ledger = {"asks": []}
    required_broll.record(NS(index={"words": []}), ledger, "Soma için haber görüntüsü koy")
    item = schemas["identify_picture_subjects"]["properties"]["pictures"]["items"]
    assert "filmed" in item["required"]
    assert ledger["required_pictures"][0]["filmed"] is True


def _passed_ctx(ledger, verdict=None):
    edl = canvas_edl("9:16")
    row = {"version": 33, "json": edl}
    return NS(versions_written=[33], index={"video": {"width": 3840, "height": 2160}},
              verification_request="belgesel", latest_edl=lambda: row,
              verification_records={33: {"status": "passed", "complete_preview_passed": True}},
              ask_ledger=ledger, ask_verdict=verdict)


def test_a_passed_render_names_the_asks_still_open_instead_of_finish_now():
    ledger = {"asks": [{"id": "a1", "want": "Real news footage of each named event"},
                       {"id": "a2", "want": "Cinematic grade"}, {"id": "picture1", "want": "Show Soma"}],
              "required_pictures": [{"id": "picture1", "supply": "NEWS FOOTAGE for \"Soma\": https://y/soma"}]}
    verdict = {"asks": [{"id": "a1", "state": "not_done"}, {"id": "a2", "state": "done"}]}
    note = finishing_review.directive(_passed_ctx(ledger, verdict))
    assert "finish now" not in note
    assert "a1 (not_done): Real news footage of each named event" in note
    assert "Cinematic grade" not in note
    assert "picture1" in note and "https://y/soma" in note


def test_a_passed_render_with_every_ask_done_may_finish():
    ledger = {"asks": [{"id": "a1", "want": "Cinematic grade"}]}
    note = finishing_review.directive(_passed_ctx(ledger, {"asks": [{"id": "a1", "state": "done"}]}))
    assert "finish now" in note


def test_source_broll_runs_a_long_list_in_groups(monkeypatch):
    calls = []
    real = broll_tools._source_broll

    def spy(ctx, moments, limit, providers, place):
        if len(moments) > broll_tools.MAX_MOMENTS:
            return real(ctx, moments, limit, providers, place)
        calls.append([m["id"] for m in moments])
        return f"placed {len(moments)}"
    monkeypatch.setattr(broll_tools, "_source_broll", spy)
    monkeypatch.setattr(broll_tools, "_edl", lambda ctx: ({}, 1))
    moments = [{"query": f"event {i}", "at": i * 10} for i in range(13)]
    out = broll_tools.source_broll(NS(), moments=moments)
    assert "REJECTED" not in out
    assert [len(c) for c in calls] == [8, 5]
    assert calls[1][0] == "m9"
    assert "GROUP 2 (moments 9-13 of 13)" in out
