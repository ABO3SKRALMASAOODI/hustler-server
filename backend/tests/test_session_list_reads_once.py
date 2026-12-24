"""The admin session list opens each stored JSON document once (22 Dec 2026).

Seven `->>` on one jsonb column unpack the whole document seven times: the
30-day list took 7.3 s next to the database. Runs the list's real queries on
PostgreSQL and pins what they return, odd values included.
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import psycopg2
import pytest
from psycopg2.extras import RealDictCursor

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ops_loop import session_list                       # noqa: E402

DSN = os.environ.get("QUEUE_TEST_DATABASE_URL")
NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
JOBS = [  # payload, result -> tool, message_id, first_cut, has_url, receipt
    ({"tool": "download_url"}, {"download_receipt": {"render_type": "preview"}},
     ("download_url", None, None, False, "preview")),
    ({"message_id": 41, "first_cut": True, "url": "https://a.test"}, None,
     (None, "41", True, True, None)),
    ({"first_cut": "1", "url": ""}, {"x": 1}, (None, None, True, True, None)),
    ({"first_cut": False}, {}, (None, None, False, False, None)),
    ({}, None, (None, None, None, False, None)),
]


@pytest.fixture
def cur():
    if not DSN:
        pytest.skip("QUEUE_TEST_DATABASE_URL not set")
    conn = psycopg2.connect(DSN, cursor_factory=RealDictCursor)
    c = conn.cursor()
    c.execute("""CREATE TEMP TABLE projects (id int, user_id int, kind text,
                   title text, parent_project_id int, chat_session_id int);
                 CREATE TEMP TABLE users (id int, email text, plan text,
                   billing_plan text, is_subscribed int, billing_status text,
                   trial_status text, subscription_id text,
                   credits_monthly_limit int, is_verified int);
                 CREATE TEMP TABLE chat_messages (id int, session_id int,
                   role text, content text, meta jsonb, created_at timestamp);
                 CREATE TEMP TABLE video_jobs (id int, project_id int,
                   type text, state text, payload jsonb, result jsonb,
                   created_at timestamptz, updated_at timestamptz);
                 CREATE TEMP TABLE edls (project_id int, version int,
                   created_by text, created_at timestamptz);
                 INSERT INTO projects VALUES (10, 7, 'edit', 't', NULL, 3)""")
    yield c
    conn.rollback()
    conn.close()


def _load(cur, monkeypatch):
    monkeypatch.setattr(session_list.defs, "paying", lambda a: "FALSE")
    monkeypatch.setattr(session_list.defs, "customer", lambda a: "TRUE")
    return session_list._load(cur, [10], NOW - timedelta(days=1))


def test_the_job_fields_are_what_the_payload_holds(cur, monkeypatch):
    for i, (payload, result, _) in enumerate(JOBS):
        cur.execute("INSERT INTO video_jobs VALUES (%s,10,'agent_turn','done',"
                    "%s,%s,%s,%s)", (i, json.dumps(payload),
                                     None if result is None else json.dumps(result), NOW, NOW))
    cur.execute("INSERT INTO video_jobs VALUES (99,10,'index','done',NULL,"
                "NULL,%s,%s)", (NOW, NOW))
    got = [(j["tool"], j["message_id"], j["first_cut"], j["has_url"],
            j["receipt_type"]) for j in _load(cur, monkeypatch)["jobs"]]
    assert got[:-1] == [want for *_, want in JOBS]
    assert got[-1][:3] == (None, None, None) and not got[-1][3]


def test_the_message_fields_are_what_the_meta_holds(cur, monkeypatch):
    metas = [{"kind": "subscription_plans", "subscribe_required": True,
              "surface": "export"}, {"tool": "x", "error": "e"}, None]
    for i, meta in enumerate(metas):
        cur.execute("INSERT INTO chat_messages VALUES (%s,3,'assistant','c',"
                    "%s,%s)", (i, meta and json.dumps(meta),
                               NOW.replace(tzinfo=None)))
    a, b, c = _load(cur, monkeypatch)["messages"]
    assert (a["kind"], a["wall_surface"], a["subscribe_gate"]) == (
        "subscription_plans", "export", "true")
    assert (b["tool"], b["error"], b["kind"]) == ("x", "e", None)
    assert c["kind"] is None and c["subscribe_gate"] is None


def test_no_query_reads_one_document_field_by_field():
    import inspect
    source = inspect.getsource(session_list._load)
    assert len(re.findall(r"m\.meta->", source)) == 0
    assert len(re.findall(r"j\.payload->", source)) == 0
    assert source.count("j.result->'") == 1
