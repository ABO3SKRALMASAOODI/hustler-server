"""Ticket #2740: a U+0000 in any string the worker writes never fails the
write (psycopg2 refused it and the agent turn died at its last write)."""

import json

import psycopg2.extensions
from psycopg2.extras import Json

import db  # noqa: F401  (registers the adapters)


def _q(value):
    return psycopg2.extensions.adapt(value).getquoted()


def test_plain_text_param_drops_nul():
    assert _q("Molim\x00 vas") == b"'Molim vas'"


def test_plain_text_unchanged_without_nul():
    text = "it's fine \\u0000 literal"
    assert _q(text) == psycopg2.extensions.QuotedString(text).getquoted()


def test_text_list_param_drops_nul():
    assert b"\x00" not in _q(["a\x00", "b"])


def test_json_wrapper_drops_nul_in_keys_and_values():
    out = Json({"t\x00": ["x\x00y", {"z": "\x00"}], "n": 1}).getquoted()
    assert json.loads(out.decode()[1:-1]) == {"t": ["xy", {"z": ""}], "n": 1}


def test_dumped_json_text_with_escaped_nul_is_cleaned():
    text = json.dumps({"reply": "Gotovo\x00."})
    assert json.loads(_q(text).decode()[1:-1]) == {"reply": "Gotovo."}


def test_real_write_round_trip_without_server():
    # mogrify-equivalent: the full query text holds no NUL
    q = psycopg2.extensions.adapt(("a\x00", Json({"k": "v\x00"})))
    assert b"\x00" not in q.getquoted() and b"\\u0000" not in q.getquoted()
