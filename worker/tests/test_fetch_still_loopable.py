"""17 Dec 2026, marketing recording e45807: six previews of one turn failed with "ffmpeg failed (exit 8) ... Option loop
not found". A fetched still was a GIF saved under a .jpg name; the renderer lays every still with ``-loop 1``, which the
gif (and mov, for AVIF/HEIC) demuxer does not take. The product now stores such a still as the PNG of its picture."""
import os
import shutil
import subprocess

import pytest

import url_media

FF = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(not FF, reason="needs ffmpeg")


def _loops(path):
    return subprocess.run([FF, "-v", "error", "-loop", "1", "-t", "0.2", "-i", path, "-f", "null", "-"],
                          capture_output=True, text=True).returncode == 0


def test_a_gif_saved_as_jpg_is_stored_as_a_still_every_render_can_loop(tmp_path):
    png, fake = str(tmp_path / "a.png"), str(tmp_path / "stock.jpg")
    subprocess.run([FF, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=320x240:d=1", "-frames:v", "1", png], check=True)
    subprocess.run([FF, "-v", "error", "-y", "-i", png, "-f", "gif", fake], check=True)
    assert not _loops(fake)                                # the failure as the preview met it
    still = url_media._as_loopable_still(fake)
    assert still != fake and still.endswith(".png") and _loops(still)
    assert url_media.classify(still)[0] == url_media.KIND_IMAGE
    assert url_media._as_loopable_still(png) == png        # a real still is kept as it is
