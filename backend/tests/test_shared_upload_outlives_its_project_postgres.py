"""P0 #3576 / #1590 (24 Dec 2026): deleting a project never takes the file
another project was promised.

User 3992 put a video in a new project and deleted the old one. /uploads/dedup
had answered "already here" and named the old project's file; the delete wiped
it before the index copied it. Three analyses failed ("the earlier upload this
project reuses is gone") and the player got media error 4. An account on the
wall has no copy until checkout, so for it the window never closed.

Real tables, in a throwaway schema (QUEUE_TEST_DATABASE_URL).
"""
import threading
import time

import jwt
import pytest
from datetime import datetime, timedelta, timezone

from tests.test_dedup_every_account_postgres import (  # noqa: F401
    HASH, SECRET, SIZE, pytestmark, v, world)

OLD_KEY = "originals/6834/a.mp4"


@pytest.fixture
def shop(world, monkeypatch):  # noqa: F811
    """(ask, delete, cur, objects): one real client, a bucket in memory."""
    ask, jobs, cur = world
    cur.execute("""
      ALTER TABLE projects ADD COLUMN parent_project_id int,
        ADD COLUMN kind text, ADD COLUMN meta jsonb;
      ALTER TABLE client_events DROP CONSTRAINT client_events_project_id_fkey;
      CREATE TABLE chat_sessions(id int PRIMARY KEY);
      CREATE TABLE video_jobs(id serial, project_id int, state text, result jsonb);
      CREATE TABLE indexes(video_sha256 text, project_id int);
      CREATE TABLE llm_calls(project_id int);
      CREATE TABLE edls(project_id int);""")
    objects = {OLD_KEY: SIZE, "proxies/6834/p.mp4": 5}
    monkeypatch.setattr(v.storage, "head_bytes", objects.get)

    def wipe(pid, keep=()):
        gone = [k for k in objects
                if k.split("/")[1] == str(pid) and k not in keep]
        for k in gone:
            del objects[k]
        return len(gone)
    monkeypatch.setattr(v.storage, "delete_project_objects", wipe)
    monkeypatch.setattr(v.storage, "delete_key",
                        lambda k: objects.pop(k, None))
    monkeypatch.setattr(v, "_upload_wall", lambda *a, **k: False)
    app = ask.__closure__[[c for c in ask.__code__.co_freevars].index("app")
                          ].cell_contents

    def delete(project):
        token = jwt.encode({"sub": "3907", "exp": datetime.now(timezone.utc)
                            + timedelta(hours=1)}, SECRET, algorithm="HS256")
        r = app.test_client().delete(
            f"/projects/{project}", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.get_json()
        return r.get_json()
    return ask, delete, cur, objects


def _promised(cur):
    cur.execute("SELECT id, meta FROM assets WHERE project_id = 6836")
    return cur.fetchone()


def test_a_promised_file_outlives_the_project_it_came_from(shop):
    ask, delete, cur, objects = shop
    assert ask()["dedup"] is True
    delete(6834)
    # The file the second project still has to copy, and nothing else.
    assert set(objects) == {OLD_KEY}
    assert _promised(cur)["meta"]["dedup_src"] == OLD_KEY
    # It goes with the last project that needed it.
    delete(6836)
    assert objects == {}


def test_once_the_copy_is_made_the_old_file_is_wiped(shop):
    ask, delete, cur, objects = shop
    ask()
    cur.execute("UPDATE assets SET meta = meta || '{\"upload_state\": \"ready\"}'"
                " WHERE project_id = 6836")
    delete(6834)
    assert objects == {}


def test_deleting_the_new_project_leaves_the_old_ones_file(shop):
    ask, delete, cur, objects = shop
    ask()
    delete(6836)
    assert OLD_KEY in objects


def test_an_upload_deleted_while_it_is_compared_is_not_promised(shop, monkeypatch):
    """The browser then sends the file, as for any new upload."""
    ask, delete, cur, objects = shop

    def head(key):
        size = objects.get(key)
        if key == OLD_KEY and size:
            delete(6834)            # between the comparison and the promise
        return size
    monkeypatch.setattr(v.storage, "head_bytes", head)
    assert ask() == {"dedup": False}
    assert _promised(cur) is None


def test_a_delete_during_the_promise_waits_and_keeps_the_file(shop, monkeypatch):
    ask, delete, cur, objects = shop
    seen = {}

    def wall(*a, **k):              # inside the promise's transaction
        t = seen["t"] = threading.Thread(target=delete, args=(6834,))
        t.start()
        time.sleep(0.7)
        seen["waiting"] = t.is_alive()
        return False
    monkeypatch.setattr(v, "_upload_wall", wall)
    assert ask()["dedup"] is True
    seen["t"].join(10)
    assert seen["waiting"] and not seen["t"].is_alive()
    assert OLD_KEY in objects and _promised(cur) is not None
