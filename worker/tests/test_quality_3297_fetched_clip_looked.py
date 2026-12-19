"""#3297 (p6861, 17 Dec): a 184 s scene pack of Neymar dribbling was fetched;
a keyless look at 108-162 s went to the 0.87 s upload and failed, then two
hand-picked frames of the pack decided the turn and the customer was asked
for footage the project already held. A keyless look past the main video
reads the clip that runs that long, and a long clip barely seen in the turn
is looked at across its shots."""
from types import SimpleNamespace

import agent_tools


class _DB:
    def __init__(self, rows):
        self.rows = rows

    def run(self, fn, *a, **k):
        if fn is agent_tools.dbx.assets_by_kinds:
            return self.rows
        return None


def test_a_keyless_look_past_the_main_video_reads_the_long_clip():
    ctx = SimpleNamespace(duration=0.866, project_id=1, db=_DB([
        {"storage_key": "fetched/1/new.mp4", "duration_s": 184.0},
        {"storage_key": "fetched/1/old.mp4", "duration_s": 240.0}]))
    notes = []
    name, args = agent_tools._resolve_from_project(
        ctx, "look_at_asset", {"times": [108, 112, 160]}, notes)
    assert name == "look_at_asset" and args["asset_key"] == "fetched/1/new.mp4"
    assert "fetched/1/new.mp4" in notes[0]
    # seconds the main video holds still read the main video
    name, args = agent_tools._resolve_from_project(
        ctx, "look_at_asset", {"times": [0.2, 0.5]}, [])
    assert name == "look_at" and "asset_key" not in args
    # nothing runs that long: the main video's reader answers as before
    name, _ = agent_tools._resolve_from_project(
        ctx, "look_at_asset", {"times": [300]}, [])
    assert name == "look_at"


def test_a_long_clip_seen_twice_is_looked_at_across_its_shots(tmp_path, monkeypatch):
    from PIL import Image
    asset = {"id": 9, "kind": "video_clip", "width": 1920, "meta": {},
             "storage_key": "fetched/1/new.mp4"}
    monkeypatch.setattr(agent_tools, "_resolve_media_asset",
                        lambda ctx, key, kinds: (asset, None))
    monkeypatch.setattr(agent_tools, "_asset_media_duration", lambda ctx, a: 184.0)
    decoded = []

    def frames(ctx, a, times, **kw):
        decoded.append(list(times))
        out = []
        for i, _t in enumerate(times):
            p = tmp_path / f"f{len(decoded)}_{i}.jpg"
            Image.new("RGB", (64, 36)).save(p)
            out.append((i, str(p)))
        return out, None
    monkeypatch.setattr(agent_tools, "_asset_frames", frames)
    ctx = SimpleNamespace(workdir=str(tmp_path), pending_images=[],
                          sight_out=True, direct_sight=False, job={"id": 3})
    out = agent_tools.look_at_asset(ctx, "fetched/1/new.mp4", times=[112.3, 160.1])
    assert 112.3 in decoded[0] and 160.1 in decoded[0]
    assert len(decoded[0]) >= agent_tools.LONG_LOOK_MIN_FRAMES
    assert "across the whole clip" in out
    # once the clip has been seen widely, a narrow look stays narrow
    agent_tools.look_at_asset(ctx, "fetched/1/new.mp4", times=[50.0])
    assert decoded[1] == [50.0]
