"""#3361 p6062 / #3352 p6872 (19 Dec 2026): a typed line that asks for nothing
to be made ("new project", "don't edit anything, just load the videos") is an
answer turn, not an edit. The brief's first reading of "new project" was
edit-with-no-requirement; the retry was only told an edit needs one, carried
the earlier asks forward, and the editor rebuilt the old cut and waited 11
minutes for a preview. The model reads it again with the answer reading named,
and an answer turn gets the Studio's real controls and no push to edit."""
import agent_loop
import request_contract as rc
from test_request_contract import context


def test_empty_edit_reading_is_read_again_with_the_answer_reading_named(monkeypatch):
    ctx = context()
    ctx.semantic_contract = None
    ctx.verification_request = ctx.user_message = "new project"
    seen = []

    def fake_call(_ctx, _name, _schema, _system, evidence):
        seen.append(evidence.get("validation_error"))
        if len(seen) == 1:
            return {"mode": "edit", "requirements": [], "output_count": 1,
                    "timing_policy": "edit", "music_requested": False,
                    "changed_lanes": []}
        return {"mode": "inspect", "output_count": 1, "timing_policy": "edit",
                "music_requested": False, "changed_lanes": [],
                "requirements": [{"source_ref": 0, "action": "inspect",
                                  "description": "Say how to start a new project."}]}

    monkeypatch.setattr(rc, "_call", fake_call)
    brief = rc.ensure(ctx)
    assert seen[0] is None
    assert "mode=inspect" in seen[1] and "earlier asks" in seen[1]
    assert brief["mode"] == "inspect"
    assert [r["action"] for r in brief["requirements"]] == ["inspect"]


def test_compile_prompt_and_schema_name_navigation_and_change_nothing():
    mode = rc.CONTRACT_SCHEMA["properties"]["mode"]["description"]
    assert "new project" in mode and "don't edit anything" in mode
    assert "Earlier editing asks are" in rc.COMPILE


def test_answer_turn_is_never_pushed_to_edit_and_names_the_studio_controls():
    ctx = context()
    ctx.semantic_contract = dict(ctx.semantic_contract, mode="inspect")
    ctx.versions_written = []
    ctx.rendered_versions = set()
    assert agent_loop._edit_changed_nothing(ctx) is False
    note = agent_loop.ANSWER_TURN_NOTE
    assert "+ New Project" in note and "+ Media" in note
    assert "start no render" in note
    src = open(agent_loop.__file__).read()
    assert 'get("mode") == "inspect":\n            messages.append({"role": "system", "content": ANSWER_TURN_NOTE})' in src
