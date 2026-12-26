"""P0 #77 (26 Dec, p6944): every request saved during the analysis runs, on real PostgreSQL.

A customer paid, the brief the wall had held (3,612 characters) was saved while the video was analysed,
and they typed one more short message. Only the newest message got a turn; the brief never ran."""
import os
import sys
import uuid
from pathlib import Path

import pytest

psycopg2 = pytest.importorskip("psycopg2")
from psycopg2.extras import Json, RealDictCursor  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db  # noqa: E402
import gate_lift  # noqa: E402

PROJECT, SESSION, USER = 6944, 7049, 4009


@pytest.fixture
def conn(monkeypatch):
    dsn = os.environ.get("QUEUE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("local/CI test PostgreSQL required")
    if psycopg2.extensions.parse_dsn(dsn).get("host") not in ("127.0.0.1", "localhost"):
        pytest.fail("only a local database is allowed")
    monkeypatch.setattr(db, "subscribe_gate_applies", lambda conn, uid: False)
    monkeypatch.setattr(db, "saved_request_admission",
                        lambda conn, p, u, gated=None, lane_here=True: ("enqueue", {}))
    monkeypatch.setattr(db.harness_route, "stamp", lambda *a, **k: None)
    c = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        with c.cursor() as cur:
            schema = "saved_" + uuid.uuid4().hex
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET LOCAL search_path TO "{schema}"')
            cur.execute("""CREATE TABLE chat_messages (id bigint PRIMARY KEY, session_id int, role text,
                content text, meta jsonb, created_at timestamptz DEFAULT now())""")
            cur.execute("""CREATE TABLE assets (id serial PRIMARY KEY, project_id int, kind text,
                created_at timestamptz)""")
            cur.execute("""CREATE TABLE video_jobs (id serial PRIMARY KEY, project_id int, user_id int, type text,
                state text DEFAULT 'queued', progress int, result jsonb, payload jsonb,
                created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now())""")
            cur.execute("INSERT INTO assets (project_id, kind, created_at) VALUES (%s, 'original', now() - "
                        "interval '20 minutes')", (PROJECT,))
        yield c
    finally:
        c.rollback()        # the schema goes with the transaction
        c.close()


def _say(conn, mid, text, role="user", minutes_ago=5, **meta):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO chat_messages VALUES (%s, %s, %s, %s, %s, now() - make_interval(mins => %s))",
                    (mid, SESSION, role, text, Json(meta), minutes_ago))


def _jobs(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT id, payload FROM video_jobs ORDER BY id")
        return cur.fetchall()


def _resume(conn):
    newest = db.pending_user_message(conn, PROJECT, SESSION)
    return newest, db.resolve_pending_auto_resume(conn, PROJECT, SESSION, USER, newest["id"], {"k": 1})


def test_the_paid_brief_runs_first_and_the_live_turn_takes_the_later_message(conn):
    _say(conn, 189806, "the paid brief", client_msg_id="replay-189805")
    _say(conn, 189807, "look at the cards that tell the story")
    newest, out = _resume(conn)
    jobs = _jobs(conn)
    assert newest["id"] == 189807
    assert [j["payload"]["message_id"] for j in jobs] == [189806, 189807]
    assert out == {"state": "enqueued", "job_id": jobs[0]["id"]}
    assert all(j["payload"]["auto_resumed"] and j["payload"]["k"] == 1 for j in jobs)
    # the live turn, started on the brief, adopts the later message at its first step
    took = db.adopt_queued_agent_steers(conn, PROJECT, jobs[0]["id"], SESSION, 189806)
    assert [m["id"] for m in took["messages"]] == [189807] and took["job_ids"] == [jobs[1]["id"]]
    # an index retry queues nothing more
    assert db.pending_user_message(conn, PROJECT, SESSION) is None
    assert db.resolve_pending_auto_resume(conn, PROJECT, SESSION, USER, 189807)["state"] == "consumed"
    assert len(_jobs(conn)) == 2


def test_messages_between_the_first_and_the_newest_are_adopted_too(conn):
    for mid, text in ((1, "highlights of the concert"), (2, "for tiktok"), (3, "in multiple videos")):
        _say(conn, mid, text)
    _resume(conn)
    first, _ = _jobs(conn)
    took = db.adopt_queued_agent_steers(conn, PROJECT, first["id"], SESSION, 1)
    assert [m["id"] for m in took["messages"]] == [2, 3]


@pytest.mark.parametrize("earlier", [
    dict(text="same words"),                                   # sent twice
    dict(text="a link", link_only=True),                       # became the main video
    dict(text="refused", subscribe_gated=True),                # the wall answered it
    dict(text="what can you do?", minutes_ago=60),             # chat from before the upload
    dict(text="Your video is on its way", role="assistant"),
])
def test_one_waiting_request_is_one_turn(conn, earlier):
    _say(conn, 1, earlier.pop("text"), **earlier)
    _say(conn, 2, "same words")
    _resume(conn)
    assert [j["payload"]["message_id"] for j in _jobs(conn)] == [2]


def test_an_answered_request_never_runs_again(conn):
    _say(conn, 1, "first"), _say(conn, 2, "second"), _say(conn, 3, "third")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO video_jobs (project_id, type, state, payload) VALUES (%s, 'agent_turn', 'done', %s)",
                    (PROJECT, Json({"message_id": 2})))
    _resume(conn)
    assert [j["payload"]["message_id"] for j in _jobs(conn)] == [2, 3]


def test_a_lifted_gate_runs_the_earlier_request_too(conn):
    _say(conn, 1, "the brief")
    _say(conn, 2, "and make it short", subscribe_gated=True)
    _say(conn, 3, "choose a plan", role="assistant", request_message_id=2, subscribe_gate=True)
    out = gate_lift.resume_one(conn, {"user_id": USER, "project_id": PROJECT, "session_id": SESSION,
                                      "reply_id": 3, "message_id": 2})
    jobs = _jobs(conn)
    assert out["state"] == "enqueued" and out["job_id"] == jobs[0]["id"]
    assert [j["payload"]["message_id"] for j in jobs] == [1, 2]
