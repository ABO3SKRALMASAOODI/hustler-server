"""#3547: a finished preview serves an identical later version, on real PostgreSQL."""
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

psycopg2 = pytest.importorskip("psycopg2")
from psycopg2.extras import RealDictCursor  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db  # noqa: E402


@pytest.fixture
def conn():
    dsn = os.environ.get("QUEUE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("local/CI test PostgreSQL required")
    if psycopg2.extensions.parse_dsn(dsn).get("host") not in ("127.0.0.1", "localhost"):
        pytest.fail("only a local database is allowed")
    c = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        with c.cursor() as cur:
            schema = "carry_" + uuid.uuid4().hex
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET LOCAL search_path TO "{schema}"')
            cur.execute("""CREATE TABLE assets (id serial PRIMARY KEY, project_id int, kind text, storage_key text,
                bytes bigint, duration_s float, width int, height int, fps float, sha256 text, meta jsonb,
                created_at timestamptz DEFAULT now())""")
            cur.execute("CREATE TABLE edls (id serial PRIMARY KEY, project_id int, version int, json jsonb)")
            for v, edl in ((2, {"keep": [[1, 10]]}), (7, {"keep": [[1.0, 10]]}), (8, {"keep": [[1, 9.5]]})):
                cur.execute("INSERT INTO edls (project_id, version, json) VALUES (7, %s, %s)", (v, json.dumps(edl)))
        yield c
    finally:
        c.rollback()        # the schema goes with the transaction
        c.close()


def _preview(conn, **meta):
    m = {"variant": "preview", "quality": "approval", "edl_version": 2, "picture_qc": {}, "audio_qc": {}, "tp_v": 3, **meta}
    return db.insert_asset(conn, 7, "render", "m/7/a.mp4", bytes_=5, duration_s=9.0, width=1080, height=1920,
                           fps=30, sha256="s", meta=m)


def _id(row):
    return row["id"] if isinstance(row, dict) else row


def test_an_identical_version_gets_the_finished_file(conn):
    first = _id(_preview(conn))
    new = db.carry_preview(conn, 7, first, 7, "m/7/b.mp4")
    assert new["id"] != first and new["storage_key"] == "m/7/b.mp4" and new["bytes"] == 5
    assert new["meta"] == {"variant": "preview", "quality": "approval", "edl_version": 7, "picture_qc": {},
                           "audio_qc": {}, "tp_v": 3, "carried_from": first}
    assert db.find_render_asset(conn, 7, "preview", 7)["id"] == new["id"]
    assert db.find_render_asset(conn, 7, "preview", 2)["id"] == first


def test_a_different_edit_a_draft_or_an_unchecked_preview_is_not_carried(conn):
    assert db.carry_preview(conn, 7, _id(_preview(conn)), 8, "k") is None
    assert db.carry_preview(conn, 7, _id(_preview(conn, quality="draft")), 7, "k") is None
    assert db.carry_preview(conn, 7, _id(_preview(conn, audio_qc=None)), 7, "k") is None
    assert db.carry_preview(conn, 7, _id(_preview(conn, variant="comparison")), 7, "k") is None
    assert db.carry_preview(conn, 9, _id(_preview(conn)), 7, "k") is None
