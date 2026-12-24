"""#2687 (p6660): the concierge's {act, reply} answer was cut by a 600-token
ceiling and posted to the customer as raw JSON."""
from routes import video


def test_a_cut_act_reply_is_never_posted_raw():
    # The act flag the cut object already wrote is kept; the cut reply is
    # never posted as raw JSON (main's P0 #77 repair decides the line).
    reply, act = video._parse_act('{"act": true, "reply": "Starting the fix: '
                                  "I'll cut everything after")
    assert act is True and reply and "{" not in reply
    reply, act = video._parse_act('{"act": false, "reply": "Done. Next I will')
    assert "{" not in reply and act is False


def test_a_cut_answer_is_asked_again_with_more_room(monkeypatch):
    sent = []

    class R:
        status_code, text, ok = 200, "", True

        def __init__(self, body):
            self._b = body

        def json(self):
            return self._b

    def post(url, headers, json, timeout):
        sent.append(json["max_tokens"])
        if len(sent) == 1:
            return R({"stop_reason": "max_tokens", "content": [
                {"type": "text", "text": '{"act": true, "reply": "Star'}]})
        return R({"stop_reason": "end_turn", "content": [
            {"type": "text", "text": '{"act": true, "reply": "On it."}'}],
            "usage": {"input_tokens": 5, "output_tokens": 7}})

    import requests
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(video.provider_creds, "key", lambda name: "k")
    raw, _rec = video._concierge_claude(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "do it"}], True)
    assert len(sent) == 2 and sent[1] == 2 * sent[0]
    assert video._parse_act(raw) == ("On it.", True)


def test_whole_answers_and_plain_text_are_unchanged():
    assert video._parse_act('{"act": true, "reply": "On it."}') == ("On it.", True)
    assert video._parse_act("Just chatting.") == ("Just chatting.", False)
