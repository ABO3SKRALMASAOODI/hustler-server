"""P0 #1355 (13 Dec 2026, project 6777): a customer paid, pressed Download and
was told to wait for an original nobody was sending any more; nothing
remembered the export. The answer now says which of the two it is, and landing
the original starts the export."""
import os
from contextlib import contextmanager

import psycopg2
import pytest
from flask import Flask, jsonify
from psycopg2.extras import Json, RealDictCursor

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")

from routes import video                                    # noqa: E402

URL = os.getenv("QUEUE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires isolated PostgreSQL")
KEY = "originals/6777/a.mp4"

SCHEMA = """
CREATE TEMP TABLE client_events(id serial PRIMARY KEY, user_id int,
  project_id int, kind text, asset_id int, detail jsonb,
  created_at timestamptz DEFAULT clock_timestamp());
CREATE TEMP TABLE edls(project_id int, version int, json jsonb);
CREATE TEMP TABLE video_jobs(id serial PRIMARY KEY, project_id int, type text,
  state text, payload jsonb);
CREATE TEMP TABLE assets(id serial PRIMARY KEY, project_id int, kind text,
  storage_key text, meta jsonb);
INSERT INTO edls VALUES (6777, 10, '{}'), (6777, 14, '{}');
"""


@pytest.fixture
def world(monkeypatch):
    conn = psycopg2.connect(URL, cursor_factory=RealDictCursor)
    cur = conn.cursor()
    cur.execute(SCHEMA)

    @contextmanager
    def db(*_a, **_k):
        yield conn

    def event(user, project, kind, asset_id=None, detail=None, origin="client"):
        cur.execute("INSERT INTO client_events (user_id, project_id, kind, "
                    "detail) VALUES (%s, %s, %s, %s)",
                    (user, project, kind, Json(dict(detail or {}, origin=origin))))

    monkeypatch.setattr(video, "vdb", db)
    monkeypatch.setattr(video, "record_client_event", event)
    monkeypatch.setattr(video, "_subscribe_gate_applies", lambda *a: False)
    asked = []

    def final(_cur, user, project, version, **kw):
        asked.append((user, project, version))
        return jsonify(job_id=1)

    monkeypatch.setattr(video, "_request_final", final)
    with Flask(__name__).app_context():
        yield cur, event, asked
    conn.rollback()
    conn.close()


def blocked(event):
    event(3875, 6777, "export_blocked", origin="server",
          detail={"code": "original_uploading", "version": 10})


def test_landing_starts_the_waiting_export_once_at_the_newest_version(world):
    _cur, event, asked = world
    blocked(event)
    ready = ({"upload_state": "ready"}, 200)
    assert video._start_waiting_export(3875, 6777, ready) is ready
    video._start_waiting_export(3875, 6777, ready)
    assert asked == [(3875, 6777, 14)]


def test_nothing_starts_unasked_or_before_the_file_lands(world):
    _cur, event, asked = world
    video._start_waiting_export(3875, 6777, ({}, 200))
    blocked(event)
    video._start_waiting_export(3875, 6777, ({"error": "x"}, 400))
    assert asked == []


def test_an_export_already_started_is_not_started_again(world):
    _cur, event, asked = world
    blocked(event)
    event(3875, 6777, "export_job_started", origin="server")
    video._start_waiting_export(3875, 6777, ({}, 200))
    assert asked == []


def test_a_running_edit_holds_it_until_the_edit_is_done(world, monkeypatch):
    cur, event, asked = world
    blocked(event)
    start = video._request_final
    monkeypatch.setattr(video, "_request_final", lambda *a, **k: (
        jsonify(code="edit_in_progress"), 409))
    video._start_waiting_export(3875, 6777, ({}, 200))
    event(3875, 6777, "upload_original_ready", origin="server")
    cur.execute("INSERT INTO video_jobs (project_id, type, state) "
                "VALUES (6777, 'agent_turn', 'running')")
    assert video._landed_waiting_exports(cur, 3875) == []
    cur.execute("UPDATE video_jobs SET state = 'done'")
    assert video._landed_waiting_exports(cur, 3875) == [6777]
    monkeypatch.setattr(video, "_request_final", start)
    video._start_waiting_export(3875, 6777)
    assert asked == [(3875, 6777, 14)]
    assert video._landed_waiting_exports(cur, 3875) == []


def test_a_stopped_upload_is_not_called_uploading(world):
    cur, event, _asked = world
    event(3875, 6777, "upload_progress", detail={"kind": "original"})
    assert video._original_is_sending(cur, 6777) is True
    cur.execute("UPDATE client_events SET created_at = now() - interval '11 min'")
    event(3875, 6777, "upload_progress", detail={"kind": "clip"})
    assert video._original_is_sending(cur, 6777) is False


def test_a_handed_off_upload_moves_the_projects_own_percentage(world):
    cur, _event, _asked = world
    cur.execute("INSERT INTO assets (project_id, kind, storage_key, meta) VALUES "
                "(6777, 'original', %s, %s)",
                (KEY, Json({"upload_state": "pending", "upload_progress": 0.8771})))
    for frac in (0.9263, 0.5):
        video._note_original_progress(6777, KEY, frac)
        cur.execute("SELECT meta FROM assets")
        assert cur.fetchone()["meta"]["upload_progress"] == 0.9263
