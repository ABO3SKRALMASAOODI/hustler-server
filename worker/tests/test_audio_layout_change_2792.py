"""P0 #2792-#2794 (p6698, 8 Dec 2026): a TikTok download whose last AAC frames
switch to a '2 channels (LFE+LFE2)' layout failed every index with ffmpeg exit
234 after writing every frame. media.run now runs the same command once more
with the changed audio frames dropped, and the index carries on."""
import os
import stat

import pytest

import media

# The production log, in the order ffmpeg 8.1 prints it: the audio-filter
# error first, then the muxer and encoder summary that fills the error tail.
FAIL_LOG = r"""[af#0:1 @ 0x10880c200] Reconfiguring filter graph because audio parameters changed to 48000 Hz, 2 channels (LFE+LFE2), fltp
[auto_aresample_0 @ 0x14861cc70] [SWR @ 0x1225f8000] Input channel layout '2 channels (LFE+LFE2)' is not supported
[auto_aresample_0 @ 0x14861cc70] Failed to configure output pad on auto_aresample_0
[af#0:1 @ 0x10880c200] Error reinitializing filters!
[af#0:1 @ 0x10880c200] Task finished with error code: -22 (Invalid argument)
[af#0:1 @ 0x10880c200] Terminating thread with return code -22 (Invalid argument)
[mp4 @ 0x118605390] Starting second pass: moving the moov atom to the beginning of the file
[out#0/mp4 @ 0x1186051e0] video:2287KiB audio:278KiB subtitle:0KiB other streams:0KiB global headers:0KiB muxing overhead: 1.095066%
""" + "\n".join(f"[libx264 @ 0x62cc5d6d2bc0] summary line {i} " + "x" * 120
                for i in range(30)) + "\nConversion failed!\n"


@pytest.fixture
def fake_ffmpeg(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "fail.log"
    log.write_text(FAIL_LOG)
    calls = tmp_path / "calls.txt"
    script = bindir / "ffmpeg"
    script.write_text(f"""#!/bin/sh
echo "$*" >> "{calls}"
case " $* " in
  *" -drop_changed:a 1 "*) last=""; for a in "$@"; do last="$a"; done; echo ok > "$last"; exit 0;;
esac
cat "{log}" >&2
exit 234
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return calls


def test_detects_the_production_log():
    assert media._audio_param_change(FAIL_LOG.splitlines())
    assert not media._audio_param_change(
        ["[vf#0:0 @ 0x1] Error reinitializing filters!",
         "Conversion failed!"])
    assert not media._audio_param_change(None)


def test_drop_changed_goes_before_every_input():
    cmd = ["ffmpeg", "-y", "-i", "a.mp4", "-i", "b.png", "-c:v", "copy", "o.mp4"]
    out = media._drop_changed_audio(cmd)
    assert out == ["ffmpeg", "-y",
                   *media.AUDIO_PARAM_CHANGE_INPUT_ARGS, "-i", "a.mp4",
                   *media.AUDIO_PARAM_CHANGE_INPUT_ARGS, "-i", "b.png",
                   "-c:v", "copy", "o.mp4"]


def test_run_carries_on_past_a_layout_change(fake_ffmpeg, tmp_path):
    dst = tmp_path / "out.mp4"
    media.run(["ffmpeg", "-y", "-i", "src.mp4", "-c:a", "aac", str(dst)])
    assert dst.read_text().strip() == "ok"
    lines = fake_ffmpeg.read_text().splitlines()
    assert len(lines) == 2 and "-drop_changed:a 1" in lines[1]


def test_progress_encode_carries_on_too(fake_ffmpeg, tmp_path):
    """The index proxy runs with -progress (the merged-stream branch)."""
    dst = tmp_path / "proxy.mp4"
    seen = []
    media.run(["ffmpeg", "-y", "-i", "src.mp4", "-progress", "pipe:1",
               "-nostats", "-movflags", "+faststart", str(dst)],
              progress_cb=seen.append, expected_out_s=17.85)
    assert dst.read_text().strip() == "ok"


def test_other_failures_are_not_rerun(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.txt"
    script = bindir / "ffmpeg"
    script.write_text(f'#!/bin/sh\necho x >> "{calls}"\n'
                      'echo "src.mp4: No such file or directory" >&2\nexit 254\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(media.MediaError):
        media.run(["ffmpeg", "-y", "-i", "src.mp4", "o.mp4"])
    assert calls.read_text().count("x") == 1


def test_audio_presence_carries_on_too(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "fail.log"
    log.write_text(FAIL_LOG)
    script = bindir / "ffmpeg"
    script.write_text(f"""#!/bin/sh
case " $* " in
  *" -drop_changed:a 1 "*) echo "[Parsed_volumedetect_0 @ 0x1] max_volume: 0.0 dB" >&2; exit 0;;
esac
cat "{log}" >&2
exit 234
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    assert media.audio_has_signal("src.mp4") is True
