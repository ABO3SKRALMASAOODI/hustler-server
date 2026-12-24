"""Ticket #1935, 8 Dec 2026: a sound-only MAIN upload failed its index.

A customer (p6691) uploaded a WhatsApp voice note (.mp4, sound, no picture)
as the project's video. run_index_job probed it with media.probe, which needs
a picture, and failed three times ("No video stream found in file"); the
customer left. The product now gives the sound a picture (its waveform on a
9:16 frame), keeps the upload as it came, and indexes the pictured video
through the ordinary path.
"""
import os
import shutil
import subprocess

import pytest

import indexer
import media


def _ff(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True,
                   timeout=120)


@pytest.fixture
def voice_note(tmp_path):
    snd = str(tmp_path / "WhatsApp Audio.mp4")
    _ff("-f", "lavfi", "-i", "sine=f=440:d=5", "-c:a", "aac", snd)
    return snd


def test_old_probe_refuses_a_sound_only_file(voice_note):
    with pytest.raises(media.MediaError, match="No video stream"):
        media.probe(voice_note)


def test_sound_gets_a_picture_with_its_sound(voice_note, tmp_path):
    out = str(tmp_path / "pictured.mp4")
    dur = media.give_sound_a_picture(voice_note, out)
    info = media.probe(out)
    assert dur == pytest.approx(5.0, abs=0.1)
    assert (info["width"], info["height"]) == (1080, 1920)
    assert info["has_audio"] is True
    assert info["duration"] == pytest.approx(5.0, abs=0.25)
    assert media.audio_has_signal(out)


class _Stop(BaseException):
    pass


def test_index_job_gives_a_sound_only_original_a_picture(monkeypatch,
                                                         tmp_path,
                                                         voice_note):
    store = {"originals/7/v.mp4": voice_note}
    seen = {"meta": [], "bytes": []}
    monkeypatch.setattr(indexer.config, "TMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(indexer.config, "index_source_should_stream",
                        lambda kind, size: False)
    monkeypatch.setattr(indexer.storage, "exists", lambda key: key in store)
    monkeypatch.setattr(indexer.storage, "download_to",
                        lambda key, dst: shutil.copyfile(store[key], dst))

    def copy_object(src, dst):
        path = str(tmp_path / os.path.basename(dst))
        shutil.copyfile(store[src], path)
        store[dst] = path
    monkeypatch.setattr(indexer.storage, "copy_object", copy_object)

    def upload_file(path, key, ctype):
        keep = str(tmp_path / ("up_" + os.path.basename(path)))
        shutil.copyfile(path, keep)
        store[key] = keep
    monkeypatch.setattr(indexer.storage, "upload_file", upload_file)
    monkeypatch.setattr(indexer, "_refuse_unfinished_source", lambda a: None)
    monkeypatch.setattr(indexer, "_set_progress", lambda *a, **k: None)
    monkeypatch.setattr(indexer, "_claude_trial_index_scope",
                        lambda *a: (None, None))
    monkeypatch.setattr(indexer, "_company_recorders", lambda *a: (None, None))
    monkeypatch.setattr(indexer, "storyboard_after_ready", lambda *a: False)

    def stop_after_probe(*a, **k):
        raise _Stop()
    monkeypatch.setattr(indexer, "_ensure_playable_copy", stop_after_probe)

    class DB:
        def run(self, fn, *a, **k):
            name = getattr(fn, "__name__", "")
            if name == "get_asset":
                return {"id": 3, "project_id": 7, "kind": "original",
                        "storage_key": "originals/7/v.mp4",
                        "bytes": os.path.getsize(voice_note), "meta": {}}
            if name == "get_project":
                return {"chat_session_id": 11}
            if name == "update_asset_meta":
                seen["meta"].append(a[1])
            if name == "update_asset_bytes":
                seen["bytes"].append(a[1])
            if name == "update_asset_probe":
                seen["probe"] = a[1:]
            return None

    with pytest.raises(_Stop):
        indexer.run_index_job(DB(), {"id": 1, "project_id": 7, "user_id": 9,
                                     "payload": {"asset_id": 3}})
    # The upload as it came is kept; the key now holds a video.
    kept = "originals/7/sound_only_v.mp4"
    assert kept in store and not media.has_video_stream(store[kept])
    assert media.has_video_stream(store["originals/7/v.mp4"])
    assert {"picture_from_sound": True, "sound_only_src": kept,
            "no_video": False} in seen["meta"]
    assert seen["bytes"] and seen["bytes"][0] > 0
    duration, width, height = seen["probe"][:3]
    assert (width, height) == (1080, 1920)
    assert duration == pytest.approx(5.0, abs=0.25)
