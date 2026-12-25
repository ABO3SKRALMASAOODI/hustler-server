"""#2179 (p6934, p6467): words typed during analysis that ask for no edit must not cost the automatic first cut.

p6934 typed two camera file names while the upload was analysed; the names were run as the brief, the first turn
replaced the first cut and ended in a question, and the film they saw was the upload unchanged. A model now reads
the typed words: a real request is still the brief (owner decision D2), words that ask for no edit are kept as
context and the first cut runs. When no model can read them, they stay the brief as before.

Run:  python -m pytest tests/test_typed_during_analysis.py -q     (from worker/)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_tools                                            # noqa: E402
import db as dbx                                              # noqa: E402
import first_cut                                              # noqa: E402
import indexer                                                # noqa: E402
from schemas import default_edl                               # noqa: E402

P6934_FIRST = "DJI_20000107032902_0390_D.MP4\nDJI_20000107032956_0391_D.MP4"
REAL_REQUEST = ("Faça a edit boa pra eu postar no tiktok, coloque o som de como se tivesse escrevendo no início "
                "onde aparece as palavras")


class _Db:
    def __init__(self, message):
        self.message = {"id": 189693, "content": message, "meta": {}}
        self.context_only, self.first_cut, self.resumed, self.said = [], [], [], []

    def run(self, fn, *args):
        if fn is dbx.has_index_greet:
            return False
        if fn is dbx.latest_edl:
            return {"version": 1, "json": default_edl(29.04)}
        if fn is dbx.pending_user_message:
            return None if self.context_only else dict(self.message)
        if fn is dbx.mark_message_context_only:
            self.context_only.append(args)
            return True
        if fn is dbx.get_project:
            return {"id": 6934, "kind": "edit"}
        if fn is first_cut.project_admission:
            return {"first_cut": True}
        if fn is first_cut.enqueue:
            self.first_cut.append(args)
            return 555
        if fn is dbx.add_message:
            self.said.append(args)
        return None


def _run(monkeypatch, message, answer):
    db = _Db(message)
    asked = []

    def ask_text(system, user, **kw):
        asked.append(user)
        return None if answer is None else {"text": answer, "model": "claude-haiku-5-5",
                                            "prompt_tokens": 10, "completion_tokens": 5}
    monkeypatch.setattr(indexer, "_greet_lane", lambda: (object(), "claude-haiku-5-5"))
    monkeypatch.setattr(indexer.llm, "ask_text", ask_text)
    monkeypatch.setattr(indexer.config, "OPENAI_API_KEY", "")
    monkeypatch.setattr(indexer, "_sweep_tray_placements", lambda *a, **k: 0)
    monkeypatch.setattr(indexer, "_greet_via_llm", lambda *a, **k: "ready")
    monkeypatch.setattr(indexer, "_resolve_pending_auto_resume",
                        lambda *a, **k: db.resumed.append(a) or {"state": "enqueued", "job_id": 146967})
    info = {"duration": 29.04}
    index = {"video": {"duration": 29.04, "width": 3840, "height": 2160}, "words": [], "shots": [], "silences": []}
    try:
        indexer._finish_setup(db, 6934, 77, info, index, user_id=4001, asset_id=49020)
    except Exception:
        pass        # what follows the first-cut decision (greeting, previews) is not what this pins
    return db, asked


def test_p6934_file_names_are_context_and_the_first_cut_runs(monkeypatch):
    db, asked = _run(monkeypatch, P6934_FIRST, '{"asks_edit": false, "why": "only two file names"}')
    assert asked and P6934_FIRST in asked[0]
    assert db.context_only and db.context_only[0][0] == 189693
    assert not db.resumed                       # the names never run as an editing turn
    assert db.first_cut and db.first_cut[0][:2] == (6934, 4001)


def test_a_real_request_typed_during_analysis_is_still_the_brief(monkeypatch):
    db, _ = _run(monkeypatch, REAL_REQUEST, '{"asks_edit": true, "why": "asks for a TikTok edit with a sound"}')
    assert db.resumed and db.resumed[0][4] == 189693
    assert not db.context_only and not db.first_cut


def test_no_model_answer_keeps_the_message_as_the_brief(monkeypatch):
    db, _ = _run(monkeypatch, P6934_FIRST, None)
    assert db.resumed and not db.first_cut and not db.context_only


def test_the_pending_query_skips_context_messages():
    import inspect
    assert "context_only" in inspect.getsource(dbx.pending_user_message)


def test_deleting_the_only_clip_says_where_and_what_next():
    from types import SimpleNamespace
    ctx = SimpleNamespace(project={"title": "Japan trip"})
    said = agent_tools._only_footage_answer(ctx, "cutting 0.00-29.04s")
    assert not said.startswith("REJECTED")
    assert "Delete project" in said and '"Japan trip"' in said and "upload them here" in said
    assert "without asking them to confirm" in said
