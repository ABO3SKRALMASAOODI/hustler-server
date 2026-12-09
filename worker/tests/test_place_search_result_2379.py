"""P0 #2379: place_search_result downloads and places in one call, so its own acquisition's
"pending review" mark must not refuse its own placement (native agent turns, sight_out off)."""
import agent_tools
import mcp_search


class Ctx:
    sight_out = False

    def __init__(self):
        self.stock_added = []
        self._pending_visual_review_assets = set()


def _fake_acquire(ctx, id):
    key = f"stock/project/{id}-{len(ctx.stock_added)}.mp4"
    ctx.stock_added.append({"storage_key": key})
    agent_tools._mark_visual_review_pending(ctx, key, True)
    return f"Added stock clip {id!r} storage_key={key}"


def _writer(ctx, key, *_a, **_k):
    return agent_tools._pending_visual_review(ctx, key) or f"Placed {key}."


def test_place_search_result_places_what_it_just_acquired(monkeypatch):
    monkeypatch.setattr(agent_tools, "add_stock_media", _fake_acquire)
    monkeypatch.setattr(agent_tools, "add_overlay", _writer)
    monkeypatch.setattr(agent_tools, "insert_media", _writer)
    for mode in ("overlay", "insert"):
        ctx = Ctx()
        out = mcp_search.place(ctx, "pexels:123", 2.0, 3.0, mode=mode)
        assert "REJECTED" not in out
        assert out.startswith("Placed stock/project/pexels:123-0.mp4")
        assert "Acquisition evidence" in out
        assert len(ctx.stock_added) == 1


def test_place_scenes_acquire_returns_a_placeable_key(monkeypatch):
    monkeypatch.setattr(agent_tools, "add_stock_media", _fake_acquire)
    ctx = Ctx()
    key, why = mcp_search._acquire(ctx, {"id": "pexels:9"})
    assert key and not why
    assert agent_tools._pending_visual_review(ctx, key) is None


def test_other_pending_assets_stay_pending(monkeypatch):
    monkeypatch.setattr(agent_tools, "add_stock_media", _fake_acquire)
    monkeypatch.setattr(agent_tools, "add_overlay", _writer)
    ctx = Ctx()
    ctx._pending_visual_review_assets.add("fetched/other.mp4")
    mcp_search.place(ctx, "pexels:1", 0.0, 1.0)
    assert "fetched/other.mp4" in ctx._pending_visual_review_assets
