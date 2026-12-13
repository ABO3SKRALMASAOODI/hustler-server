"""p6786 (#3011): four Pexels clips the agent fetched were counted as the user's upload, so a film with none of the
user's picture measured "97% unchanged source". Media our tools fetched lives under fetched/ and is never the upload."""
from ops_loop import journeys
from ops_loop import sessions as S


def test_fetched_media_is_ours_by_where_it_is_stored():
    assert S.fetched_by_us("fetched/6786/stock/e01d.mp4")
    assert not S.fetched_by_us("originals/6786/0988.mp4")
    assert not S.fetched_by_us(None)


def test_the_journey_plays_the_users_upload_not_a_stock_clip():
    ctx = {"project": {"id": 6786}, "sources": [
        {"asset_id": 47540, "kind": "video_clip", "project_id": 6786, "storage_key": "fetched/6786/stock/a.mp4",
         "filename": "Vertical view of a wide, mostly dry pebble riverbed.mp4", "purged": False},
        {"asset_id": 47520, "kind": "original", "project_id": 6786, "storage_key": "originals/6786/b.mp4",
         "filename": "118161.mp4", "purged": False}]}
    assert journeys._pick_source(ctx)["asset_id"] == 47520
