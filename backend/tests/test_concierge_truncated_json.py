"""P0 #77 (7 Dec 2026): the Claude concierge (Haiku 5.5) spent its 600-token
cap thinking, returned a cut-off {act, reply} object, and the customer saw the
raw JSON while no edit started. A cut-off object is repaired, never posted."""
from routes import video


def test_cut_off_act_object_still_acts_with_a_clean_line():
    raw = '{"act": true, "reply": "Starting the fix: I\'ll cut everything after'
    text, act = video._parse_act(raw)
    assert act is True
    assert "{" not in text and text == "On it — starting that now."


def test_cut_off_chat_object_is_dropped_for_the_next_provider():
    text, act = video._parse_act('{"act": false, "reply": "Hi! I can help with')
    assert (text, act) == ("", False)


def test_unrepairable_json_is_never_posted():
    assert video._parse_act('{"ac') == ("", False)


def test_whole_object_and_plain_prose_unchanged():
    assert video._parse_act('{"act": true, "reply": "Cutting it now."}') == ("Cutting it now.", True)
    assert video._parse_act("Hello there") == ("Hello there", False)


def test_claude_body_turns_thinking_off_with_token_room():
    body = video._concierge_claude_body("sys", [{"role": "user", "content": "x"}])
    assert body["thinking"] == {"type": "disabled"}
    assert body["output_config"] == {"effort": "low"}
    assert body["max_tokens"] >= 1500
    plain = video._concierge_claude_body("sys", [], plain=True)
    assert "thinking" not in plain and "output_config" not in plain


def test_claude_retries_plain_when_fields_are_refused(monkeypatch):
    sent = []

    class R:
        def __init__(self, status, text, body=None):
            self.status_code, self.text, self.ok, self._b = status, text, status == 200, body

        def json(self):
            return self._b

    def post(url, headers, json, timeout):
        sent.append(json)
        if "thinking" in json:
            return R(400, '{"error": "thinking.type disabled not supported"}')
        return R(200, "", {"content": [{"type": "text", "text": '{"act": true, "reply": "On it."}'}],
                           "usage": {"input_tokens": 5, "output_tokens": 7}})

    import requests
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(video.provider_creds, "key", lambda name: "k")
    raw, rec = video._concierge_claude([{"role": "system", "content": "s"}, {"role": "user", "content": "do it"}], True)
    assert len(sent) == 2 and "thinking" not in sent[1]
    assert video._parse_act(raw) == ("On it.", True)
