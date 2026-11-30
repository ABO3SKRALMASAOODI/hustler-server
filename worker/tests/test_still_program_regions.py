from types import SimpleNamespace as NS
import agent_tools
import still_regions
import schemas


def test_fit_whole_photo_and_window_region(monkeypatch):
    edl = schemas.canvas_edl("16:9")
    edl["inserts"] = [dict(id="ins1", kind="image", asset_key="photo", at_output_s=0, duration_s=22)]
    def write(value, desc):
        validated = schemas.validate_edl(value)
        edl.update(validated.model_dump())
        return "EDL v3 " + desc
    ctx = NS(has_main_video=False, latest_edl=lambda: {"json": edl}, write_edl=write)
    assert "canvas set" in agent_tools._set_frame(ctx, "9:16", "pad_blur")
    assert edl["canvas"]["height"] == 1920 and edl["inserts"][0]["fit"] == "pad_blur"
    monkeypatch.setattr(still_regions, "treat", lambda *args: "clean")
    assert "Applied regions" in agent_tools.blur_region(ctx, 0,.74,1,.26,"black",2,20)
    assert [(i["asset_key"], i["duration_s"]) for i in edl["inserts"]] == [("photo",2),("clean",18),("photo",2)]
