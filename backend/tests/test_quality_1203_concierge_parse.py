"""#2102 p6498: the concierge's reply reached the customer as a raw
'{"act": false, "reply": "Je ne vois pas ...' fragment: an object the
output limit cut, or with prose around it, failed json.loads and the raw
text was posted."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SECRET_KEY", "x" * 40)

from routes import video as v                                 # noqa: E402

P6498 = ('{"act": false, "reply": "Je ne vois pas encore de vidéo dans le '
         'studio : importe le fichier. Je pourrai ensuite ajouter des titres, '
         'donc les transitions')


def test_a_cut_object_gives_its_reply_to_its_last_sentence():
    text, act = v._parse_act(P6498)
    assert not text.startswith("{") and "act" not in text
    assert text.endswith("importe le fichier.")
    assert act is False


def test_prose_around_the_object():
    assert v._parse_act('Sure: {"act": true, "reply": "On it."} ok') == \
        ("On it.", True)


def test_escapes_in_a_cut_string():
    text, _ = v._parse_act('{"act": true, "reply": "A \\"b\\" \\u00e9t\\u00e9. More')
    assert text == 'A "b" été.'


def test_plain_prose_is_the_reply():
    assert v._parse_act("Hello there") == ("Hello there", False)
