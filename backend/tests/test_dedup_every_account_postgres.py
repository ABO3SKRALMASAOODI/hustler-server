"""P0 #401 (14 Dec 2026): a file the account already landed is never sent twice,
plan or no plan.

User 3907 (free trial) landed a 1.65 GB file at 09:20, opened a new project at
11:20 and picked it again. /uploads/dedup answered "not known" to every account
without a plan, so all of it went up again and stopped at 283 MB in a hidden
tab. Now the dedup answer passes the same admission a finished upload does.

Real tables, in a throwaway schema (QUEUE_TEST_DATABASE_URL).
"""
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

import jwt
import psycopg2
import pytest
from flask import Flask
from psycopg2.extras import RealDictCursor

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")

from routes import video as v                                # noqa: E402

URL = os.getenv("QUEUE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires isolated PostgreSQL")

SIZE = 1647869403
HASH = "ab" * 32
SECRET = "test-secret-long-enough-for-hs256-signing"
SCHEMA = f"""
CREATE TABLE users(id int PRIMARY KEY, email text, is_subscribed int DEFAULT 0,
  plan text DEFAULT 'free');
CREATE TABLE projects(id int PRIMARY KEY, user_id int REFERENCES users(id),
  chat_session_id int, title text);
CREATE TABLE assets(id serial PRIMARY KEY, project_id int REFERENCES projects(id),
  kind text, storage_key text, bytes bigint, duration_s float, width int,
  height int, fps float, sha256 text, meta jsonb,
  created_at timestamptz DEFAULT NOW());
CREATE TABLE chat_messages(id serial PRIMARY KEY, session_id int, role text,
  content text, meta jsonb, created_at timestamptz DEFAULT NOW());
CREATE TABLE client_events(id serial PRIMARY KEY,
  user_id int REFERENCES users(id), project_id int REFERENCES projects(id),
  kind text, asset_id int, detail jsonb, created_at timestamptz DEFAULT NOW());
INSERT INTO users (id, email) VALUES (3907, 'a@example.com'), (9, 'b@example.com');
INSERT INTO projects VALUES (6834, 3907, 1, 'one'), (6836, 3907, 2, 'two'),
  (70, 9, 3, 'someone else');
INSERT INTO assets (project_id, kind, storage_key, bytes, duration_s, sha256, meta)
  VALUES (6834, 'original', 'originals/6834/a.mp4', {SIZE}, 160.5, 'cafe',
          '{{"filename": "P1002875.mp4", "quickhash": "{HASH}"}}');
"""


@pytest.fixture
def world(monkeypatch):
    assert urlparse(URL).hostname in {"localhost", "127.0.0.1", "postgres"}
    schema = "t_dedup_" + secrets.token_hex(4)
    admin = psycopg2.connect(URL, cursor_factory=RealDictCursor)
    admin.autocommit = True
    cur = admin.cursor()
    cur.execute(f"CREATE SCHEMA {schema}")
    cur.execute(f"SET search_path = {schema}")
    cur.execute(SCHEMA)
    app = Flask(__name__)
    app.config.update(SECRET_KEY=SECRET, TESTING=True, DATABASE_URL=(
        URL + ("&" if "?" in URL else "?")
        + f"options={quote(f'-csearch_path={schema}')}"))
    app.register_blueprint(v.video_bp)
    jobs = []
    monkeypatch.setattr(v, "_enqueue",
                        lambda c, p, u, t, payload: jobs.append((p, t, payload)) or 77)
    monkeypatch.setattr(v.storage, "is_configured", lambda: True)
    monkeypatch.setattr(v.storage, "head_bytes",
                        lambda k: SIZE if k == "originals/6834/a.mp4" else None)

    def ask(user=3907, project=6836, quickhash=HASH):
        token = jwt.encode({"sub": str(user), "exp": datetime.now(timezone.utc)
                            + timedelta(hours=1)}, SECRET, algorithm="HS256")
        r = app.test_client().post(
            f"/projects/{project}/uploads/dedup",
            headers={"Authorization": f"Bearer {token}"},
            json={"filename": "P1002875.mp4", "bytes": SIZE, "quickhash": quickhash})
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    try:
        yield ask, jobs, cur
    finally:
        cur.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def _second(cur):
    cur.execute("SELECT id, bytes, meta FROM assets WHERE project_id = 6836")
    return cur.fetchall()


def test_an_admitted_trial_account_sends_nothing_twice(world, monkeypatch):
    ask, jobs, cur = world
    monkeypatch.setattr(v, "_upload_wall", lambda *a, **k: False)
    out = ask()
    assert out["dedup"] is True and out["index_job_id"] == 77
    assert not out.get("subscribe_gated")
    (row,) = _second(cur)
    assert row["bytes"] == SIZE
    assert jobs == [(6836, "index", {"asset_id": row["id"],
                                     "dedup_src": "originals/6834/a.mp4"})]


def test_a_walled_account_meets_the_same_wall_without_the_transfer(world, monkeypatch):
    ask, jobs, cur = world

    def wall(c, u, p, n=None, why=None):
        why["trial_refusal"] = "used"
        return True
    monkeypatch.setattr(v, "_upload_wall", wall)
    out = ask()
    assert out["dedup"] is True and out["subscribe_gated"] is True
    assert out["index_job_id"] is None and jobs == []
    (row,) = _second(cur)
    # What the index that checkout starts copies from.
    assert row["meta"]["dedup_src"] == "originals/6834/a.mp4"
    cur.execute("SELECT meta->>'kind' AS k FROM chat_messages WHERE session_id = 2")
    assert [r["k"] for r in cur.fetchall()] == ["subscription_required"]
    cur.execute("SELECT kind, detail FROM client_events ORDER BY id")
    events = cur.fetchall()
    assert [e["kind"] for e in events] == ["upload_deduped",
                                           "subscription_upload_locked"]
    assert events[1]["detail"]["trial_refusal"] == "used"


def test_a_project_that_holds_its_video_is_left_to_create_upload(world, monkeypatch):
    ask, jobs, cur = world
    monkeypatch.setattr(v, "_more_uploads_walled", lambda *a: True)
    assert ask(project=6834) == {"dedup": False}
    assert jobs == []


def test_other_bytes_and_other_accounts_never_match(world, monkeypatch):
    ask, jobs, cur = world
    monkeypatch.setattr(v, "_upload_wall", lambda *a, **k: False)
    assert ask(quickhash="cd" * 32) == {"dedup": False}
    assert ask(user=9, project=70) == {"dedup": False}
    assert jobs == []


def test_the_second_project_plays_the_earlier_upload_until_it_has_its_own(world, monkeypatch):
    """The replay of p6836: on the wall no index copies the file, and the
    player said "Loading player" for good."""
    ask, jobs, cur = world
    monkeypatch.setattr(v, "_upload_wall", lambda *a, **k: True)
    ask()
    (row,) = _second(cur)
    cur.execute("SELECT * FROM assets WHERE id = %s", (row["id"],))
    asset = dict(cur.fetchone())
    assert v._playable_key(asset) == "originals/6834/a.mp4"
    asset["meta"] = {**asset["meta"], "upload_state": "ready"}
    assert v._playable_key(asset) == asset["storage_key"]
    # A transfer still in the customer's browser has no earlier upload.
    assert v._playable_key({"storage_key": "k", "meta": {"upload_state": "pending"}}) == "k"
