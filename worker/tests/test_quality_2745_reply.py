"""p6665 (the #2745 payer): the zooms were rebuilt in one slice and the next
slice replied "I didn't change anything further, because this part of your
request is already done", ending on a stray ',''," tail."""
import agent_loop
import schemas
from score import asks


class _Ctx:
    def __init__(self, start, latest):
        self.turn_start_edl = start
        self._latest = latest

    def latest_edl(self):
        return self._latest


def _edl(zooms):
    edl = schemas.validate_edl(schemas.default_edl(60.0), 60.0).model_dump()
    edl.setdefault("effects", {})
    edl["effects"] = dict(edl["effects"] or {}, zooms=zooms)
    return edl


def test_the_next_slice_is_told_what_this_request_already_changed():
    z = [{"id": "kb01", "mode": "push_in", "start": 6.6, "end": 36.0,
          "strength": 0.08, "cx": 0.5, "cy": 0.45}]
    ctx = _Ctx({"version": 16, "json": _edl([])},
               {"version": 17, "json": _edl(z)})
    note = agent_loop._continuation_note(ctx, {"work_slices": 1})
    assert "v16 -> v17" in note and "zoom" in note.lower()
    assert "never as already done" in note
    # a first slice, or a slice with nothing written yet, gets nothing
    assert agent_loop._continuation_note(ctx, None) == ""
    same = _Ctx({"version": 17, "json": _edl(z)},
                {"version": 17, "json": _edl(z)})
    assert agent_loop._continuation_note(same, {"work_slices": 1}) == ""


def test_a_run_of_empty_string_tails_is_cut_whole():
    keys = {"line", "asks", "id"}
    value, n = asks.repair_strings(
        {"line": "I could not confirm it eases out gently at each "
                 "title.','','"}, keys)
    assert value["line"].endswith("title.") and n == 1
    kept, n = asks.repair_strings({"line": "the word 'x', 'y' stays"}, keys)
    assert kept["line"] == "the word 'x', 'y' stays" and n == 0
