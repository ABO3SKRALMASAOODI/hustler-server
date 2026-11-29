import agent_tools as tools


def test_photo_request_preserves_both_uploaded_keys():
    keys = ["images/6379/2e01867788e0.webp", "images/6379/67ba90c60e35.jpg"]
    name, args, _ = tools._normalize_tool_call("look_at_asset", {"sections": keys})
    assert (name, args) == ("compare_uploaded_media", {"asset_keys": keys})


def test_single_photo_reaches_still_reader_without_times(monkeypatch):
    key = "images/6379/photo.jpg"
    name, args, _ = tools._normalize_tool_call("look_at_asset", {"sections": [key]})
    assert (name, args) == ("look_at_asset", {"asset_key": key})
    from types import SimpleNamespace
    ctx = SimpleNamespace()
    monkeypatch.setattr(tools, "_resolve_media_asset", lambda *a: ({"kind": "image_ref"}, None))
    monkeypatch.setattr(tools, "_asset_local_path", lambda *a: "photo.jpg")
    monkeypatch.setattr(tools, "_deliver_frames", lambda ctx, frames, *a: frames)
    assert tools.look_at_asset(ctx, **args) == ["photo.jpg"]
