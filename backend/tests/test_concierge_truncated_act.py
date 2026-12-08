"""#2687 (p6660): the concierge's {act, reply} answer was cut by a 600-token
ceiling and posted to the customer as raw JSON."""
from routes import video


def test_a_cut_act_reply_is_salvaged():
    reply, act = video._parse_act('{"act": true, "reply": "Starting the fix: '
                                  "I'll cut everything after")
    assert act is True and not reply.startswith("{")
    assert reply.startswith("Starting the fix")
    reply, act = video._parse_act('{"act": false, "reply": "Done. Next I will')
    assert reply == "Done." and act is False


def test_whole_answers_and_plain_text_are_unchanged():
    assert video._parse_act('{"act": true, "reply": "On it."}') == ("On it.", True)
    assert video._parse_act("Just chatting.") == ("Just chatting.", False)
