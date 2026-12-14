"""#787: a graded 549 s 4K export took 30 minutes on the box (job 144434).

The customer had asked for 50 Mb/s or more: a large export with a bitrate
target at or above the ceiling encodes with the faster preset, which spends
the bits. A long 4K file's black check reads keyframes instead of decoding
everything again. (The idle cores an export borrows: box/tests.)"""
import shutil
import subprocess
from types import SimpleNamespace as NS

import pytest

import config
import media
import renderer


def _preset(enc):
    return enc[enc.index("-preset") + 1]


@pytest.mark.parametrize("size", [(3840, 2160), (2160, 3840), (2560, 1440)])
def test_a_large_high_bitrate_final_uses_the_faster_preset(size):
    enc = renderer.final_video_encode(*size, 29.97, 100000)
    assert _preset(enc) == config.FINAL_PRESET_LARGE == "superfast"
    assert enc[enc.index("-crf") + 1] == str(config.FINAL_CRF)
    cap = renderer.final_rate_cap_kbps(*size, 29.97)
    assert enc[enc.index("-maxrate") + 1] == f"{cap}k"
    # without that target only the preset differs
    plain = renderer.final_video_encode(*size, 29.97)
    assert _preset(plain) == config.FINAL_PRESET
    assert [x for x in plain if x != config.FINAL_PRESET] == \
        [x for x in enc if x != config.FINAL_PRESET_LARGE]


def test_smaller_finals_and_tight_targets_keep_their_preset():
    assert _preset(renderer.final_video_encode(1080, 1920, 30, 100000)) == \
        config.FINAL_PRESET
    assert _preset(renderer.final_video_encode(3840, 2160, 30, 8000)) == \
        config.FINAL_PRESET


def test_a_long_4k_files_black_check_reads_keyframes(monkeypatch):
    cmds = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k:
                        cmds.append(cmd) or NS(stderr="", returncode=0))
    media.black_seconds("a.mp4", 548.85, pixels=3840 * 2160)
    media.black_seconds("a.mp4", 548.85, pixels=1920 * 1080)
    media.black_seconds("a.mp4", 40.0, pixels=3840 * 2160)
    assert ["-skip_frame" in c for c in cmds] == [True, False, False]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not on PATH")
def test_both_presets_write_the_same_stream_headers(tmp_path):
    """Finals are stitched by copy from an earlier final's packets, which may
    carry the other preset: the decoder configuration must not differ."""
    heads = []
    for preset in (config.FINAL_PRESET, config.FINAL_PRESET_LARGE):
        enc = renderer.final_video_encode(2560, 1440, 30)
        enc[enc.index("-preset") + 1] = preset
        out = tmp_path / f"{preset}.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=s=2560x1440:r=30:d=0.4", *enc, "-pix_fmt",
                        "yuv420p", str(out)], check=True)
        heads.append(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=extradata",
             "-show_data", "-of", "default=nk=1", str(out)], check=True,
            capture_output=True).stdout)
    assert heads[0] and heads[0] == heads[1]
