"""#2325: the music tools must find a placed track by its storage_key.

Every music item in edl["music"] is written with `storage_key` (add_music,
swap_music, add_library_music). rhythm_tools._music_asset read `asset_key`,
so analyze_music / plan_to_music got None and failed on every placed track
("'None' is not a music/audio/video_clip asset"). This runs the real
_music_asset and checks the key it hands to the resolver.
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agent_tools                                        # noqa: E402
from tools_ext import rhythm_tools                        # noqa: E402


def _stub(monkeypatch, seen):
    def resolve(ctx, key, kinds):
        seen.append(key)
        if not key:
            return None, f"REJECTED: {key!r} is not a music asset"
        return {"storage_key": key, "kind": "music"}, None
    monkeypatch.setattr(agent_tools, "_resolve_media_asset", resolve)
    monkeypatch.setattr(agent_tools, "_asset_local_path",
                        lambda ctx, a: "/tmp/" + a["storage_key"])


def test_music_item_with_storage_key_resolves(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)
    item = {"id": "mus1", "storage_key": "fetched/6534/9193c8293da3.mp3",
            "start": 0.0}
    asset, path = rhythm_tools._music_asset(object(), item)
    assert seen == ["fetched/6534/9193c8293da3.mp3"]
    assert asset["storage_key"] == "fetched/6534/9193c8293da3.mp3"
    assert path.endswith("9193c8293da3.mp3")


def test_legacy_asset_key_still_resolves(monkeypatch):
    seen = []
    _stub(monkeypatch, seen)
    rhythm_tools._music_asset(object(), {"asset_key": "audio/1/a.mp3"})
    assert seen == ["audio/1/a.mp3"]
