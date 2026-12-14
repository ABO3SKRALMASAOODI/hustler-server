"""P0 #1932 (14 Dec 2026, project 6604): a failed export is rendered again
while its project is open.

v84 failed on 7 and 8 Dec on two renderer faults that were fixed and live
within hours. Nothing rendered it again; a week later the customer deleted
the project and started over."""
import os
from pathlib import Path

import psycopg2
import pytest
from psycopg2.extras import Json, RealDictCursor

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")

from routes import video                                    # noqa: E402

URL = os.getenv("QUEUE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires isolated PostgreSQL")
EDL = {"version": 84, "json": {}}
ORIGINAL = {"duration_s": 158, "meta": {}}


@pytest.fixture
def world(monkeypatch):
    conn = psycopg2.connect(URL, cursor_factory=RealDictCursor)
    cur = conn.cursor()
    cur.execute("""
        CREATE TEMP TABLE video_jobs(id serial PRIMARY KEY, project_id int,
          user_id int, type text, state text, payload jsonb,
          created_at timestamptz DEFAULT now(),
          updated_at timestamptz DEFAULT now());
        CREATE TEMP TABLE assets(id serial PRIMARY KEY, project_id int,
          kind text, meta jsonb);""")
    events = []

    def enqueue(_cur, project, user, kind, payload):
        cur.execute("INSERT INTO video_jobs (project_id, user_id, type, state,"
                    " payload) VALUES (%s, %s, %s, 'queued', %s) RETURNING id",
                    (project, user, kind, Json(payload)))
        return cur.fetchone()["id"]

    monkeypatch.setattr(video, "_enqueue", enqueue)
    monkeypatch.setattr(video, "_export_edl_error", lambda *a: None)
    monkeypatch.setattr(video, "_flash_flag", lambda *a: {})
    monkeypatch.setattr(video, "record_client_event",
                        lambda *a, **k: events.append(a[2]))
    yield cur, events
    conn.rollback()
    conn.close()


def job(cur, state="failed", hours=2, kind="final", version=84, **payload):
    cur.execute("INSERT INTO video_jobs (project_id, type, state, payload, "
                "created_at, updated_at) VALUES (6604, %s, %s, %s, "
                "now() - make_interval(hours => %s), "
                "now() - make_interval(hours => %s)) RETURNING id",
                (kind, state, Json({"edl_version": version, **payload}),
                 hours, hours))
    return cur.fetchone()["id"]


def resume(cur, original=ORIGINAL, edl=EDL):
    return video._resume_failed_export(cur, 3702, 6604, edl, original)


def test_a_failed_export_is_rendered_again_once(world):
    cur, events = world
    failed = job(cur)
    new = resume(cur)
    assert new and resume(cur) is None
    cur.execute("SELECT type, state, payload FROM video_jobs WHERE id = %s",
                (new,))
    assert dict(cur.fetchone()) == {
        "type": "final", "state": "queued",
        "payload": {"edl_version": 84, "resumes_job": failed}}
    assert events == []      # the customer took no step; the job row says it


def test_a_lasting_fault_is_tried_once_a_day(world):
    cur, _events = world
    job(cur, hours=30)
    job(cur, hours=5, resumes_job=1)
    assert resume(cur) is None
    cur.execute("UPDATE video_jobs SET created_at = now() - interval '25 h'")
    assert resume(cur)


@pytest.mark.parametrize("state,hours,version", [
    ("failed", 0, 84), ("running", 2, 84), ("done", 2, 84), ("failed", 2, 80)])
def test_nothing_else_is_rendered_again(world, state, hours, version):
    cur, _events = world
    job(cur, state=state, hours=hours, version=version)
    assert resume(cur) is None


def test_it_waits_for_a_running_edit_and_a_landing_upload(world):
    cur, _events = world
    job(cur)
    turn = job(cur, state="running", kind="agent_turn")
    assert resume(cur) is None
    cur.execute("UPDATE video_jobs SET state = 'done' WHERE id = %s", (turn,))
    assert resume(cur, {"meta": {"upload_state": "pending"}}) is None
    assert resume(cur)


def test_a_version_that_already_has_its_film_is_left_alone(world):
    cur, _events = world
    job(cur)
    cur.execute("INSERT INTO assets (project_id, kind, meta) VALUES (6604, "
                "'render', '{\"variant\": \"final\", \"edl_version\": 84}')")
    assert resume(cur) is None


def test_the_open_project_poll_runs_it():
    src = Path(video.__file__).read_text()
    heal = src.index("            _resume_failed_export(cur, user_id, project_id,")
    assert heal < src.index("SELECT DISTINCT ON (jtype) id", heal)
