"""#2278 (p6694, a paying customer; q1209 replay): "make it a little brighter
and the colors a bit more vibrant" was checked on the grade's parameters and a
few tiles; the check swung between "still dim" and "windows blown" and each
repair pass re-rendered the 9-minute film. The check now gets the rendered
picture measured before this request and now."""
import os
from types import SimpleNamespace

import numpy as np
import pytest

from score import asks

PIL = pytest.importorskip("PIL.Image")


def _sheet(path, level):
    rng = np.random.default_rng(int(level))
    img = np.clip(rng.normal(level, 30, (400, 400, 3)), 0, 255).astype(np.uint8)
    PIL.fromarray(img).save(path, quality=95)


def _preview(version, key):
    return {"edl_version": version, "storage_key": f"p/{version}.mp4",
            "screening_pages": [{"key": key, "frames": [
                {"time_s": 10.0 * i} for i in range(16)]}]}


@pytest.fixture()
def store(tmp_path, monkeypatch):
    import storage
    files = {}
    for key, level in (("sheets/v3.jpg", 70), ("sheets/v5.jpg", 92)):
        p = tmp_path / key.replace("/", "_")
        _sheet(str(p), level)
        files[key] = str(p)
    monkeypatch.setattr(storage, "download_to",
                        lambda key, local: __import__("shutil").copy(files[key], local))
    monkeypatch.setattr(asks, "stored_preview",
                        lambda ctx, v: _preview(3, "sheets/v3.jpg") if int(v) == 3 else None)
    return files


def test_the_picture_change_is_measured_on_the_renders(tmp_path, store):
    ctx = SimpleNamespace(workdir=str(tmp_path), turn_start_edl={"version": 3})
    ch = asks.picture_change(ctx, _preview(5, "sheets/v5.jpg"))
    b, a = ch["before_this_request"], ch["now"]
    assert a["luma_p10_p50_p90"][1] - b["luma_p10_p50_p90"][1] > 15
    assert ch["tile_median_luma_change"]["min"] > 10
    line = asks._picture_line(ctx, _preview(5, "sheets/v5.jpg"))
    assert line.startswith("The rendered picture, MEASURED") and "luma_p10_p50_p90" in line


def test_no_earlier_render_leaves_the_check_as_it_was(tmp_path, store):
    ctx = SimpleNamespace(workdir=str(tmp_path), turn_start_edl={"version": 4})
    assert asks.picture_change(ctx, _preview(5, "sheets/v5.jpg")) is None
    assert asks._picture_line(ctx, _preview(5, "sheets/v5.jpg")) == ""
    same = SimpleNamespace(workdir=str(tmp_path), turn_start_edl={"version": 5})
    assert asks.picture_change(same, _preview(5, "sheets/v5.jpg")) is None


def test_a_fault_never_fails_the_check(tmp_path, monkeypatch):
    def boom(ctx, v):
        raise RuntimeError("db down")
    monkeypatch.setattr(asks, "stored_preview", boom)
    ctx = SimpleNamespace(workdir=str(tmp_path), turn_start_edl={"version": 3})
    assert asks._picture_line(ctx, _preview(5, "sheets/v5.jpg")) == ""
