"""A finished changed-section proof is adopted, never rendered again.

Ticket #1991 (P0, 5 customers, 28 Nov - 11 Dec 2026): on a 30-min program
(p6743, EDL v74) the same proof batch (same ranges, same renderer signature)
was rendered three times, jobs 144887 -> 144895 -> 144900, ~10 min each,
because get_or_enqueue_preview_check_job joined only queued or running jobs.
Each slice parked 300 s, answered PREREQUISITE, ended, and the next slice's
render_preview enqueued the identical batch again: the proof never reached
the editor. A done, unsuperseded, identical proof is now the answer.
"""
import db

PROJECT, USER, VERSION = 6743, 3851, 74
RANGES = [[10.0, 14.0], [600.0, 604.0]]
PAYLOAD = {"edl_version": VERSION, "check_ranges": RANGES,
           "render_signature": "sig-v74"}


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.conn.sql.append(s)
        self._row = None
        if s.startswith("SELECT id FROM video_jobs") and \
                "state IN ('queued', 'running')" in s:
            self._row = self.conn.active
        elif s.startswith("SELECT id FROM video_jobs") and "state = 'done'" in s:
            assert "superseded_by" in s and "render_asset_id" in s
            self._row = self.conn.done
        elif s.startswith("INSERT INTO video_jobs"):
            self.conn.inserted += 1
            self._row = {"id": 999}

    def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, active=None, done=None):
        self.active, self.done = active, done
        self.sql, self.inserted = [], 0

    def cursor(self, *a, **k):
        return _Cur(self)


def test_finished_identical_proof_is_adopted():
    conn = _Conn(done={"id": 144895})
    job_id, created = db.get_or_enqueue_preview_check_job(
        conn, PROJECT, USER, dict(PAYLOAD))
    assert (job_id, created) == (144895, False)
    assert conn.inserted == 0


def test_running_proof_still_joined_first():
    conn = _Conn(active={"id": 144900}, done={"id": 144895})
    assert db.get_or_enqueue_preview_check_job(
        conn, PROJECT, USER, dict(PAYLOAD)) == (144900, False)


def test_no_finished_proof_renders_once():
    conn = _Conn()
    assert db.get_or_enqueue_preview_check_job(
        conn, PROJECT, USER, dict(PAYLOAD)) == (999, True)
    assert conn.inserted == 1
