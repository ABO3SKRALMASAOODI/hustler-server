"""p6737 (#2908): the upload's own 1.6 s dark TikTok outro sat before the
end card in every version. The index measures where a dark tail starts;
the first EDL ends on the last picture when no words fall in it."""
import shutil
import subprocess

import pytest

import media
import schemas


def test_first_edl_ends_on_the_last_picture():
    idx = {"video": {"dark_tail_s": 22.47}, "words": [{"t0": 1, "t1": 9}]}
    assert schemas.first_edl(idx, 24.566)["keep"] == [[0.0, 22.47]]


def test_words_in_the_dark_or_no_tail_keep_the_whole_video():
    idx = {"video": {"dark_tail_s": 22.47}, "words": [{"t0": 22, "t1": 23}]}
    assert schemas.first_edl(idx, 24.566)["keep"] == [[0.0, 24.57]]
    assert schemas.first_edl({"video": {}}, 10.0)["keep"] == [[0.0, 10.0]]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_black_ending_is_measured_and_a_dim_scene_is_not(tmp_path):
    def clip(name, tail):
        out = str(tmp_path / name)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=160x120:r=25:d=4", "-f", "lavfi", "-i",
                        f"color=c={tail}:s=160x120:r=25:d=2", "-filter_complex",
                        "[0][1]concat=n=2:v=1[v]", "-map", "[v]", out],
                       check=True)
        return out
    assert abs(media.dark_tail_start(clip("b.mp4", "black"), 6.0) - 4.0) < 0.15
    assert media.dark_tail_start(clip("d.mp4", "0x303030"), 6.0) is None
