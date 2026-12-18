"""#2746 (p6664, a Plus payer): "make it look professional with color
grading ... matching colors for different camera angles". The preview check
filed the upload's repeated phrase, black ending and quiet mix as repair
errors; the agent cut, normalised the loudness and rendered 13 times. The
ask ledger (a model's reading) now carries what the request leaves as it is,
and findings about those parts are advisories the reply offers."""
import quality_verifier as qv
import request_scope
import schemas
from score import asks


def _rows():
    return [
        qv._finding("repeated_phrase", "story",
                    'Repeated words: "what but what but" at 221.79s - cut '
                    "source 221.79-224.24 with cut_range."),
        qv._finding("review_finding", "visual_review",
                    "picture QC: BLACK TAIL 544.77-546.41s: the programme "
                    "ends on 1.64s of black picture", severity="error"),
        qv._finding("review_finding", "audio_review",
                    "the whole mix is quiet: -18.4 LUFS against the -14 "
                    "social target", severity="error"),
        qv._finding("review_finding", "visual_review",
                    "picture QC: FACE CUT BY THE frame edge at 12.0s",
                    severity="error"),
    ]


def test_parts_of_our_own_findings():
    parts = [request_scope.finding_part(r) for r in _rows()]
    assert parts == ["cuts", "cuts", "audio", None]


def test_a_grade_only_request_leaves_cuts_and_audio_advisory():
    out = request_scope.demote_outside(_rows(), ["cuts", "audio"])
    sev = [r["severity"] for r in out]
    assert sev == ["advisory", "advisory", "advisory", "error"]
    assert all((r["evidence"] or {}).get("outside_request")
               for r in out[:3])
    # nothing left: every finding stays as it was
    assert [r["severity"] for r in request_scope.demote_outside(
        _rows(), [])] == ["error"] * 4


def test_the_record_passes_when_only_left_parts_have_notes():
    edl = schemas.validate_edl(schemas.default_edl(60.0), 60.0).model_dump()
    kw = dict(preview={"edl_version": 3, "storage_key": "k", "duration_s": 60},
              visual_findings=["picture QC: BLACK TAIL 58.4-60s: the "
                               "programme ends on 1.6s of black picture"],
              audio_findings=["the whole mix is quiet: -18.4 LUFS against "
                              "the -14 social target"])
    held = qv.build_verification_record(7, 3, {}, edl, {}, **kw)
    assert held["status"] == "repair_required"
    free = qv.build_verification_record(7, 3, {}, edl, {},
                                        leave=["cuts", "audio"], **kw)
    assert free["status"] == "passed", free["unresolved_findings"]


def test_the_ledger_carries_leave_and_the_note_names_it():
    led = asks.settle({"lang": "en", "start": "current", "frame": "first_cut",
                       "leave": ["audio", "cuts", "bogus"],
                       "asks": [{"said": "color grading", "want": "graded",
                                 "kind": "edit", "span": "whole",
                                 "cut": "none", "length": "none", "items": [],
                                 "how": "look", "where": "whole film",
                                 "pass": "graded", "otherwise": "",
                                 "devices": []}]},
                      schemas.default_edl(60.0))
    assert led["leave"] == ["cuts", "audio"]
    note = asks.editor_note(led)
    assert "LEAVE AS IT IS" in note and "loudness" in note
    assert "leave" in asks.LEDGER_SCHEMA["required"]
    assert "LEAVE AS IT IS" not in asks.editor_note(dict(led, leave=[]))
