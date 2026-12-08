"""The server's own forensics rows are not held to the browser's hourly cap.

#401, 5 Dec 2026: user 3702 sent 62 clips into project 6604 in an hour. Each
writes two server rows (upload_started, upload_landed), so from about the 31st
clip on, record_client_event's 60-an-hour cap dropped the server's landing rows.
Asset 45568 landed at 20:12:43 with no upload_landed row, and the intake paged
it as an upload that "stopped without landing" (P0). The cap exists because the
beacon routes are a loop a page controls; server rows are one per real action.
"""
import os

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")

import pytest                                                # noqa: E402

from routes import video                                     # noqa: E402


@pytest.fixture
def db(monkeypatch):
    state = {"n": 0, "inserts": []}

    class Connection:
        def cursor(self):
            return self

        def execute(self, sql, params=None):
            if "INSERT INTO client_events" in sql:
                state["inserts"].append(params)
            if "COUNT(*)" in sql:
                state["origin"] = params[1]

        def fetchone(self):
            return {"n": state["n"]}

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(video.psycopg2, "connect", lambda url, **k: Connection())
    monkeypatch.setattr(video, "_project_for_user", lambda *a: {"id": 6604})
    return state


def record(kind, origin):
    return video.record_client_event(3702, 6604, kind,
                                     detail={"bytes": 236902363},
                                     origin=origin, db_url="x")


def test_a_landing_after_sixty_server_rows_in_an_hour_is_still_recorded(db):
    db["n"] = 60
    assert record("upload_landed", "server")
    assert len(db["inserts"]) == 1
    assert db["inserts"][0][:3] == (3702, 6604, "upload_landed")
    assert db["origin"] == "server"


def test_the_browser_beacons_keep_their_hourly_cap(db):
    db["n"] = video.MAX_CLIENT_EVENTS_PER_HOUR
    assert not record("upload_progress", "client")
    assert db["inserts"] == []


def test_server_rows_still_have_a_backstop_against_a_runaway_writer(db):
    db["n"] = video.MAX_SERVER_EVENTS_PER_HOUR
    assert not record("upload_landed", "server")
    assert db["inserts"] == []
