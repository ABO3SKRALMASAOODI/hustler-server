"""A wrong phone display matrix can be repaired without changing the export raster."""
import numpy as np
from PIL import Image

import agent_tools
import media
import renderer
from score import asks
from test_reference_video_window import _Ctx
from w1d_support import render


def test_upright_picture_keeps_the_input_raster_and_reaches_the_render(tmp_path, monkeypatch):
    raw = str(tmp_path / "raw.mp4")
    tagged = str(tmp_path / "tagged.mp4")
    media.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "color=blue:s=256x144:r=25:d=2",
               "-vf", "drawbox=x=0:y=72:w=iw:h=72:c=red:t=fill", "-c:v", "libx264", raw])
    media.run(["ffmpeg", "-y", "-display_rotation:v:0", "-90", "-i", raw, "-c", "copy", tagged])
    info = media.probe(tagged)
    assert (info["width"], info["height"], info["display_rotation"]) == (144, 256, -90)
    ctx = _Ctx(W=144, H=256, duration=2)
    ctx.workdir = str(tmp_path)
    ctx.index["video"].update(info)
    ctx.native_proxy_path = lambda: tagged
    ctx.edl["keep"] = [[0, 2]]

    def read_sheet(_ctx, _name, _schema, _system, parts, **kwargs):
        assert sum(p.get("type") == "image_url" for p in parts) == 4
        return {"upright_view": "B", "correct_orientation": True, "keep_source_canvas": True, "asks": [
            {"kind": "edit", "said": "Make it upright and keep the source resolution."}]}, {}

    monkeypatch.setattr(asks, "_call", read_sheet)
    ledger = asks.build(ctx, "Make it upright and keep the source resolution.", edl=ctx.edl)
    assert ledger["source_turn"] == -90 and ledger["keep_source_canvas"]
    agent_tools.set_frame(ctx, "source", mode="pad_blur", rotation=ledger["source_turn"],
                          keep_source_canvas=ledger["keep_source_canvas"])
    assert ctx.edl["frame"]["keep_source_canvas"]
    out = str(tmp_path / "out.mp4")
    render(ctx.edl, tagged, out, idx=ctx.index, duration=2)
    actual = media.probe(out)
    assert (actual["width"], actual["height"]) == (144, 256)
    assert renderer._composition_geometry(ctx.edl, tagged, False)[:2] == (144, 256)
    oriented = media.oriented_index(ctx.index, -90)
    assert asks.output_size(ctx.edl, oriented) == [144, 256]
    thumb = str(tmp_path / "delivered.jpg")
    media.frame_at(out, .8, thumb)
    with Image.open(thumb) as img:
        picture = np.asarray(img.convert("RGB"), dtype=float)
    upper = picture[100:112, 40:100].mean(axis=(0, 1))
    lower = picture[145:156, 40:100].mean(axis=(0, 1))
    assert upper[2] - upper[0] > 140
    assert lower[0] - lower[2] > 140
