"""#787: what still held a graded 549 s 4K export over its deadline after the
cores and the black check: two table passes where one gives the same pixels,
packed RGB frames around the grade, and a 3.4 GB original over two streams."""
import importlib.util
import shutil
import subprocess
from types import SimpleNamespace as NS

import pytest

import config
import gradelut
import renderer
import storage as _storage

CUSTOM = {"shadows": 0.1, "contrast": 1.05, "exposure": 0.4,
          "highlights": -0.1, "saturation": 1.1, "temperature": 0.05}
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"),
                                  reason="ffmpeg not on PATH")


def _apart(grade, gc, footage=False):
    """The grade as it was emitted before: each part baked alone."""
    # 15 Dec: preset and custom share one contrast curve (renderer.grade_chain_unbaked); the parts are the
    # preset without its contrast, the custom without its contrast, and that curve
    preset, custom, curve = renderer.grade_chain_parts(grade, gc)
    chain = ",".join(gradelut.fast_chain(c) for c in (preset, ",".join(x for x in (custom, curve) if x)) if c)
    # the footage path converts to planar RGB first (GRADE_PLANAR); the reference does the same
    return chain.replace("lutrgb=", f"{renderer.GRADE_PLANAR},lutrgb=") if footage else chain


def _frames(chain, fmt):
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=s=320x180:r=5:d=1", "-vf",
         f"format={fmt},{chain},format={fmt}", "-f", "rawvideo", "-"],
        capture_output=True)
    assert p.returncode == 0, p.stderr[-400:]
    return p.stdout


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["yuv420p", "yuva420p", "yuv420p10le"])
@pytest.mark.parametrize("grade", sorted(renderer.GRADE_FILTERS))
def test_the_merged_grade_gives_the_same_pixels(grade, fmt):
    footage = fmt != "yuva420p"           # only an overlay has alpha
    merged = renderer.global_grade_chain(grade, CUSTOM, footage=footage)
    assert "lut" in merged and ("gbrp" in merged) == (
        footage and "lutrgb=" in merged)
    assert _frames(merged, fmt) == _frames(_apart(grade, CUSTOM, footage), fmt)


@needs_ffmpeg
def test_preset_and_custom_share_one_yuv_pass():
    merged = renderer.global_grade_chain("cinematic", CUSTOM)
    assert merged.count("lutyuv=") == 1
    assert _apart("cinematic", CUSTOM).count("lutyuv=") == 2


@needs_ffmpeg
def test_only_an_unresized_final_is_graded_on_planar_frames():
    """A resize folds into the RGB conversion, where planar and packed frames
    round chroma differently: those graphs keep the frames they had, so a
    stitched piece and a whole render stay the same picture."""
    from timeline import Timeline

    def graph(preview=False, W=640, H=360, frame=None):
        edl = {"keep": [[0.0, 4.0]], "effects": {"grade": "cinematic"},
               "frame": frame}
        return str(renderer.build_filtergraph(
            edl, 4.0, False, Timeline(edl["keep"], [], None), None, [],
            {"words": [], "silences": [], "sentences": []}, preview, W=W, H=H, fps=30.0, src_w=640, src_h=360))
    assert "gbrp" in graph()
    assert "gbrp" not in graph(preview=True)
    assert "gbrp" not in graph(preview=True, W=320, H=180)
    assert "gbrp" not in graph(W=360, H=640,
                               frame={"ratio": "9:16", "mode": "crop"})


def test_no_grade_is_no_filter():
    assert renderer.global_grade_chain(None, None) == ""
    assert renderer.global_grade_chain("unknown", {}) == ""


@pytest.mark.parametrize("mb,large", [(40, False), (3400, True)])
def test_a_big_original_downloads_over_more_streams(
        monkeypatch, tmp_path, mb, large):
    # A private copy: other test modules replace storage.download_to for good.
    spec = importlib.util.spec_from_file_location(
        "storage_787", _storage.__file__)
    storage = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(storage)
    used = []
    monkeypatch.setattr(storage, "locate", lambda key: "s")
    monkeypatch.setattr(storage, "_head", lambda name, key: mb * 2 ** 20)
    monkeypatch.setattr(storage, "_plan", lambda: NS(read=("s",), write=("s",)))
    monkeypatch.setattr(storage, "check_workdir_capacity", lambda *a: None)
    monkeypatch.setattr(storage, "store_bucket", lambda name: "b")
    monkeypatch.setattr(storage, "store_client", lambda name: NS(
        download_file=lambda b, k, p, Config: used.append(Config)))
    storage.download_to("originals/1/x.mp4", str(tmp_path / "x"))
    want = (config.STORAGE_LARGE_DOWNLOAD_CONCURRENCY if large
            else config.STORAGE_MULTIPART_CONCURRENCY)
    assert used[0].max_concurrency == want
