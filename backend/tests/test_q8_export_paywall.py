"""Q8 (30 Oct): the export paywall says what the trial user is about to keep.

It used to answer a trial account's Download with the free plan's line,
"You're on the free plan. Upgrade to start editing." right after the account
had been editing for minutes: a confusing state at the moment that decides
the subscription. The line is now built from the version's EDL alone, and
the plans still come from the server's offer.
"""
import datetime
import inspect
import os
import sys

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routes import video  # noqa: E402
from tests.test_plans_message import Chat  # noqa: E402

FIRST_CUT = {
    "keep": [[2.0, 14.5], [14.9, 26.2], [26.6, 38.1]],
    "frame": {"ratio": "9:16", "mode": "crop"},
    "captions": {"mode": "from_transcript", "style": {"preset": "reels"}},
    "motion": [{"id": "mg1", "template": "hook_title", "params": {"text": "It will solve everything"}}],
    "fx": [{"id": "br1", "type": "broll"}, {"id": "br2", "type": "broll"}],
}


def test_the_value_line_names_only_what_the_edit_holds():
    line = video._export_value_line(FIRST_CUT)
    assert line == ("Your 35-second vertical edit is ready to download: a hook "
                    "title, captions, 2 B-roll cutaways and 3 seconds of the footage "
                    "cut out. "
                    "Choose a plan and the full-quality export starts right away.")
    bare = video._export_value_line({"keep": [[0.0, 12.0]]})
    assert bare == ("Your 12-second edit is ready to download. Choose a plan "
                    "and the full-quality export starts right away.")
    assert video._export_value_line({"keep": []}) is None
    assert video._export_value_line(None) is None
    off = dict(FIRST_CUT, captions={"mode": "off"}, fx=[], motion=[],
               keep=[[0.0, 20.0]])
    assert "captions" not in video._export_value_line(off)


def test_back_to_back_spans_are_not_called_pauses_cut():
    # p5725 (13 Nov): a 98 s film split at its 12 shot changes for dissolves
    # kept 0-98 s whole; the card said "the pauses cut".
    whole = {"keep": [[0.0, 8.0], [8.0, 18.0], [18.0, 26.0], [26.0, 34.04],
                      [34.04, 42.04], [42.04, 98.0]]}
    line = video._export_value_line(whole)
    assert line.startswith("Your 98-second edit") and "pauses" not in line
    cut = {"keep": [[0.0, 8.0], [9.2, 18.0]]}
    assert "1 second of the footage cut out" in video._export_value_line(cut)


def test_a_shot_pick_is_never_called_pauses_cut():
    # p5755 (13 Nov): the First cut picked 22 s of shots from a 137 s upload
    # with no speech on its audio; the card said "the pauses cut". The line
    # states the measured time left out, never a reason for it.
    pick = {"keep": [[12.0, 16.0], [30.0, 36.0], [60.0, 66.0], [100.0, 106.0]],
            "frame": {"ratio": "9:16"}}
    line = video._export_value_line(pick)
    assert "pause" not in line
    assert line.startswith("Your 22-second vertical edit is ready to download: "
                           "84 seconds of the footage cut out.")


def test_the_export_reply_carries_the_line_and_a_repeat_updates_it():
    chat = Chat()
    first = video._record_plans_message(chat, 3, "export",
                                        blocked_prompt={"export_version": 7, "text": ""},
                                        content="Your 35-second vertical edit is ready to download.")
    assert first["content"].startswith("Your 35-second vertical edit")
    assert first["meta"]["kind"] == "subscription_plans"
    assert first["meta"]["blocked_prompt"]["export_version"] == 7
    assert first["meta"]["subscription_offer"]["plans"]    # server plans

    class Chat2(Chat):
        def execute(self, sql, params=None):
            command = " ".join(sql.split())
            if command.startswith("UPDATE chat_messages SET content"):
                for row in self.rows:
                    if row["id"] == params[1]:
                        row["content"] = params[0]
                self._result = None
                return
            return super().execute(sql, params)
    chat2 = Chat2(chat.rows)
    again = video._record_plans_message(chat2, 3, "export",
                                        blocked_prompt={"export_version": 8, "text": ""},
                                        content="Your 31-second vertical edit is ready to download.")
    assert chat2.inserts == 0 and again["id"] == first["id"]
    assert again["content"].startswith("Your 31-second")
    assert chat2.rows[-1]["meta"]["blocked_prompt"]["export_version"] == 8


def test_a_request_reply_keeps_the_free_plan_line():
    chat = Chat()
    message = video._record_plans_message(chat, 3, "chat")
    assert message["content"] == "You’re on the free plan. Upgrade to start editing."


def test_the_trial_export_gate_builds_its_line_from_the_version():
    gate = inspect.getsource(video._request_final)
    assert "_export_value_line" in gate and '"export"' in gate
    assert "SELECT json FROM edls WHERE project_id = %s" in " ".join(gate.split()) \
        or "SELECT json FROM edls" in gate


def test_a_stock_cutaway_the_edit_does_not_use_leaves_the_media_list():
    used = {"storage_key": "fetched/5/broll/a.jpg", "meta": {"broll": True, "stock": True}}
    dropped = {"storage_key": "fetched/5/broll/b.jpg", "meta": {"broll": True, "stock": True}}
    upload = {"storage_key": "media/5/mine.mp4", "meta": {"filename": "mine.mp4"}}
    edl = {"version": 4, "json": {"fx": [{"id": "br1", "type": "broll",
                                          "source": {"kind": "asset", "asset_key": "fetched/5/broll/a.jpg"}}]}}
    assert video._unused_broll(used, edl) is False
    assert video._unused_broll(dropped, edl) is True
    assert video._unused_broll(upload, edl) is False
    assert video._unused_broll(dropped, None) is False

# ── What the line measures, on the exact timelines that got it wrong ─────────

def test_the_length_is_the_film_after_its_speed_changes():
    # #3449 (p6898 v3, 21 Dec): announced as a 60-second edit, plays 42.6 s.
    edl = {"keep": [[0.0, 60.03]],
           "speed": [{"id": "sp1", "start": 13.8, "end": 23.1, "factor": 2.0},
                     {"id": "sp2", "start": 28.5, "end": 54.0, "factor": 2.0}]}
    line = video._export_value_line(edl, 60.033)
    assert line.startswith("Your 43-second edit is ready to download")
    assert "cut out" not in line and "as you uploaded" not in line


def test_the_footage_after_the_last_span_counts_as_cut_out():
    # #3324 (p6865 v16, 17 Dec): 19.6 s of an 1095.3 s upload said "29 seconds".
    edl = {"keep": [[28.0, 29.44], [29.56, 37.36], [38.32, 45.96],
                    [46.14, 48.86]]}
    line = video._export_value_line(edl, 1095.345)
    assert line.startswith("Your 20-second edit")
    assert "1076 seconds of the footage cut out" in line
    # An unknown source length claims only what the spans prove.
    assert "29 seconds of the footage cut out" in video._export_value_line(edl)


def test_an_untouched_upload_is_not_called_an_edit():
    # #3317 (p6864 v1, 17 Dec): the seed timeline, exported as it came.
    seed = video.wschemas.default_edl(1748.37)
    for edl in (seed, {"keep": [[0.0, 1748.37]]}):
        line = video._export_value_line(edl, 1748.37)
        assert line.startswith("Your 1748-second video is ready to download "
                               "as you uploaded it")
        assert "edit is ready" not in line
    # Anything on the picture or the sound is an edit, listed or not.
    for change in ({"effects": {"grade": {"preset": "warm"}}},
                   {"music": [{"id": "m1", "asset_key": "music/1/a.mp3",
                               "start": 0.0, "end": 9.0}]},
                   {"frame": {"ratio": "9:16", "mode": "crop"}}):
        assert "as you uploaded" not in video._export_value_line(
            dict(seed, **change), 1748.37)
    assert "as you uploaded" not in video._export_value_line(
        {"keep": [[0.0, 900.0]]}, 1748.37)


def test_a_row_the_shared_length_cannot_read_still_gets_its_line():
    line = video._export_value_line({"keep": [{"start": 0, "end": 12}]}, 12.0)
    assert line.startswith("Your 12-second")
