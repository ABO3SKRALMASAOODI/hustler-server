"""#2174 (p6466, 1 Dec 2026): the first film's sound pass held a 48-min
programme's audio four times over in the heap (capture_output + .copy(), the
spine buffer, renderer_source's tobytes and a float64 gain curve): 3.1 GB on a
2 GiB agent slot, so the kernel killed every first cut of that upload.

A long decode and the programme buffer now live in disk-backed maps, and the
leveller probe streams the programme and gains it chunk by chunk, with the
same result as before."""
import shutil
import subprocess
import tracemalloc

import numpy as np
import pytest

import first_film_sound as F
from score import sound

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None,
                                reason="needs ffmpeg")


def _tone(path, seconds):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=f=220:d={seconds}:r=16000", "-f", "lavfi", "-i",
                    f"anoisesrc=d={seconds}:c=pink:r=16000:a=0.05",
                    "-filter_complex",
                    "[0][1]amix=inputs=2,aformat=channel_layouts=stereo",
                    "-c:a", "pcm_s16le", str(path)], check=True)
    return str(path)


def _disk_backed(a):
    base = a
    while getattr(base, "base", None) is not None:
        base = base.base
    return not a.flags.owndata and not isinstance(base, (bytes, np.ndarray))


def test_long_decode_and_programme_buffer_are_disk_backed(tmp_path, monkeypatch):
    src = _tone(tmp_path / "long.wav", 20)
    monkeypatch.setattr(sound, "PCM_HEAP_BYTES", 256 << 10)
    sound._pcm_cache.clear()
    a = sound.pcm(src, sound.AR, 2)
    assert a.shape == (20 * sound.AR, 2)
    assert _disk_backed(a)
    a[:10] = 0.0          # callers may still write into it (copy-on-write)
    monkeypatch.setattr(sound, "PCM_HEAP_BYTES", 1 << 30)
    sound._pcm_cache.clear()
    heap = sound.pcm(src, sound.AR, 2)
    assert not _disk_backed(heap)
    assert np.array_equal(heap[10:], a[10:])

    monkeypatch.setattr(sound, "PCM_HEAP_BYTES", 256 << 10)
    sound._pcm_cache.clear()
    fps, n = 30.0, 18 * sound.AR
    spine = [{"f": [0, 270], "src": [1.0, 10.0]},
             {"f": [270, 540], "src": [10.0, 19.0]}]
    out = sound.spine_audio(spine, fps, src, n, ch=2)
    assert out.shape == (n, 2) and _disk_backed(out)
    assert np.allclose(out[:9 * sound.AR], heap[sound.AR:10 * sound.AR], atol=1e-6)


def _reference(x, rate):
    """renderer_source as it was before #2174 (whole-array, float64 gain)."""
    import pathlib
    import tempfile
    import dialogue_level
    with tempfile.TemporaryDirectory() as temp:
        path = pathlib.Path(temp) / "levels.txt"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(rate),
                        "-ac", str(x.shape[1]), "-i", "pipe:0", "-af",
                        dialogue_level.probe_chain(str(path)), "-f", "null", "-"],
                       input=x.tobytes(), capture_output=True, check=True,
                       timeout=60)
        knots = dialogue_level.gain_knots(
            dialogue_level.parse_probe(path.read_text()))
    if not knots:
        return x.mean(axis=1), []
    ts, gains = zip(*knots)
    gain = np.interp(np.arange(len(x)) / rate, ts, gains)
    return x.mean(axis=1) * 10 ** (gain / 20), knots


def test_renderer_source_streams_with_the_same_result(tmp_path, monkeypatch):
    src = _tone(tmp_path / "prog.wav", 40)
    sound._pcm_cache.clear()
    x = np.ascontiguousarray(sound.pcm(src, sound.AR, 2))
    want, want_knots = _reference(x, sound.AR)
    monkeypatch.setattr(F, "CHUNK_FRAMES", 1 << 15)
    tracemalloc.start()
    try:
        got, knots = F.renderer_source(x, sound.AR)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert list(knots) == list(want_knots)
    assert got.dtype == np.float32 and got.shape == (len(x),)
    assert np.allclose(got, want, rtol=1e-5, atol=1e-7)
    # only the mono voice is full length: no whole-programme bytes copy and
    # no float64 gain curve (the old path peaked at 2.5x the input)
    assert peak < 0.75 * x.nbytes
