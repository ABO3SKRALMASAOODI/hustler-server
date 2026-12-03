"""#2035 (P0), p6522 / p6395: B-roll laid as overlays on one continuous
talking head. set_transitions and set_junction answered "REJECTED: this
program has no cut to decorate" because only programme blocks counted as
cuts. A cutaway's entry and exit are changes of picture: the dissolve is laid
there as the overlay's own entrance and exit, with the duration asked for."""

import copy
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import agent_tools                                         # noqa: E402
import schemas                                             # noqa: E402
import tools_ext                                           # noqa: E402,F401
from tools_ext import punctuation_tools as P               # noqa: E402

DUR = 33.388


class _DB:
    def run(self, fn, *a):
        return set()


class Ctx:
    def __init__(self, edl):
        self.db, self.project_id, self.duration = _DB(), 1, DUR
        self.index = {"words": [], "video": {"fps": 30.0, "duration": DUR},
                      "shots": [{"start": 0.0, "end": DUR}]}
        self.user_message = ""
        self._asset_perception = {}
        self._picture_map = {"fps": 30.0, "cuts": [], "shots": []}
        self.version = 12
        self.edl = schemas.validate_edl(copy.deepcopy(edl), DUR).model_dump()
        self.written = []

    def latest_edl(self):
        return {"version": self.version, "json": copy.deepcopy(self.edl)}

    def write_edl(self, edl, desc):
        self.edl = schemas.validate_edl(copy.deepcopy(edl), DUR).model_dump()
        self.written.append(desc)
        self.version += 1
        return f"EDL v{self.version - 1} -> v{self.version}: {desc}"

    def proxy_path(self):
        raise RuntimeError("no proxy in tests")


def _ov(i, start, dur, key):
    return {"id": f"ov{i}", "asset_key": f"clips/6522/{key}.mov",
            "kind": "video", "start": start, "duration_s": dur,
            "fit": "cover", "entrance": "fade", "exit": "fade"}


# p6522 at EDL v12 (ov6 removed), the version both refusals met.
P6522 = {"keep": [[0.0, DUR]], "overlays": [
    _ov(1, 1.8, 3.5, "bc6bccd159bd"), _ov(2, 10.9, 3.8, "23113ee86cb2"),
    _ov(3, 18.1, 2.6, "23113ee86cb2"), _ov(4, 20.7, 2.3, "c631c0c30071"),
    _ov(5, 23.0, 2.5, "a6a4198d26d3"), _ov(7, 27.9, 3.0, "bc6bccd159bd")]}


@pytest.fixture(autouse=True)
def _no_perception(monkeypatch):
    monkeypatch.setattr(P, "_baked_cuts", lambda ctx: ())


def _ovs(ctx):
    return {o["id"]: o for o in ctx.edl["overlays"]}


def test_p6522_set_transitions_dissolve_lands_on_the_cutaways():
    ctx = Ctx(P6522)
    out = agent_tools.set_transitions(ctx, "dissolve", duration_s=0.4,
                                      scope="scene")
    assert out.startswith("EDL"), out
    assert "REJECTED" not in out
    ovs = _ovs(ctx)
    assert all(o["transition_s"] == 0.4 for o in ovs.values())
    # abutting cutaways dissolve picture to picture: the earlier one holds
    # to its end, so the speaker never flashes between them
    assert ovs["ov3"]["exit"] is None and ovs["ov4"]["entrance"] == "fade"
    assert ovs["ov4"]["exit"] is None and ovs["ov5"]["entrance"] == "fade"
    assert ovs["ov5"]["exit"] == "fade" and ovs["ov7"]["exit"] == "fade"
    assert "cutaway seam" in out


def test_p6522_set_junction_scene_and_a_named_seam():
    ctx = Ctx(P6522)
    out = P.set_junction(ctx, "dissolve", cuts="scene", duration=0.4)
    assert out.startswith("EDL"), out
    ctx = Ctx(P6522)
    out = P.set_junction(ctx, "slide", at=[10.9], direction="left")
    assert out.startswith("EDL"), out
    ovs = _ovs(ctx)
    assert ovs["ov2"]["entrance"] == "slide_left"
    assert ovs["ov2"]["exit"] == "fade"          # only the named seam


def test_a_style_a_cutaway_cannot_draw_is_its_dissolve_and_says_so():
    ctx = Ctx(P6522)
    out = P.set_junction(ctx, "whip_up", cuts="every", duration=0.3)
    assert out.startswith("EDL"), out
    assert "drawn as the cutaway's dissolve" in out
    assert _ovs(ctx)["ov1"]["transition_s"] == 0.3


def test_none_gives_the_cutaways_hard_cuts():
    ctx = Ctx(P6522)
    out = P.set_junction(ctx, "none")
    assert out.startswith("EDL"), out
    assert all(o.get("entrance") is None for o in ctx.edl["overlays"])


def test_a_program_with_nothing_on_it_still_has_no_cut():
    ctx = Ctx({"keep": [[0.0, DUR]]})
    assert P.set_junction(ctx, "dissolve").startswith("REJECTED")


def test_the_renderer_draws_the_asked_duration():
    import inspect
    import renderer
    src = inspect.getsource(renderer)
    assert 'item.get("transition_s") or 0.35' in src
    assert schemas.OverlayItem(id="o", asset_key="k.mov", kind="video",
                               start=1, duration_s=2,
                               transition_s=0.8).transition_s == 0.8


def test_a_sub_frame_gap_between_cutaways_is_closed_and_reported():
    # p6522 replay on main: ov1 19.0+3.0 then ov2 at 22.1, a 0.1 s gap
    edl = {"keep": [[0.0, DUR]], "overlays": [
        _ov(1, 19.0, 3.0, "a"), _ov(2, 22.1, 2.9, "b")]}
    ctx = Ctx(edl)
    out = P.set_junction(ctx, "dissolve", duration=0.4)
    assert out.startswith("EDL"), out
    ovs = _ovs(ctx)
    assert ovs["ov1"]["duration_s"] == 3.1 and ovs["ov1"]["exit"] is None
    assert ovs["ov2"]["entrance"] == "fade"
    assert "closed the gap between cutaways ov1->ov2 0.10s" in out


def test_the_verifier_counts_a_cutaways_dissolve_as_a_transition():
    import quality_verifier
    edl = schemas.validate_edl(copy.deepcopy(P6522), DUR).model_dump()
    assert quality_verifier._has_transition(edl)
    bare = copy.deepcopy(P6522)
    for o in bare["overlays"]:
        o.pop("entrance"), o.pop("exit")
    assert not quality_verifier._has_transition(
        schemas.validate_edl(bare, DUR).model_dump())
