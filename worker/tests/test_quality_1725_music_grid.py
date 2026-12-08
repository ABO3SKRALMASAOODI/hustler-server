"""#1725 / #2685 (p6658, a payer): the main clip was silent, so
get_audio_analysis() failed "no decodable audio" and the reel's beat cuts had
no grid although the film's 118 BPM music was on the timeline; and one
overlay 0.02 s past a trimmed program refused the whole batch 11 times."""
import agent_tools
import schemas
from tests.w0c_support import tool_context


def _edl():
    edl = schemas.default_edl(20.0)
    edl["music"] = [{"id": "mus1", "storage_key": "music/6658/f2cb.mp3",
                     "start": 0.0, "end": 20.0, "offset_s": 0.0}]
    return edl


def test_a_silent_main_video_reads_the_films_music(monkeypatch):
    ctx, _fake = tool_context(_edl())

    def no_sound(_ctx):
        raise RuntimeError("no decodable audio in this file")
    seen = []
    monkeypatch.setattr(agent_tools, "_get_perception", no_sound)
    monkeypatch.setattr(agent_tools, "_asset_audio_analysis",
                        lambda c, k: seen.append(k) or
                        "Audio analysis of 'bosmenti_music.mp3': tempo 117.8 BPM")
    out = agent_tools.get_audio_analysis(ctx)
    assert seen == ["music/6658/f2cb.mp3"]
    assert "117.8 BPM" in out and "film's music [mus1]" in out
    assert "unavailable" not in out


def test_without_music_it_says_so(monkeypatch):
    edl = _edl()
    edl["music"] = []
    ctx, _fake = tool_context(edl)
    monkeypatch.setattr(agent_tools, "_get_perception",
                        lambda c: (_ for _ in ()).throw(RuntimeError("x")))
    assert "unavailable" in agent_tools.get_audio_analysis(ctx)


def test_an_overlay_past_the_end_ends_with_the_program():
    edl = schemas.default_edl(3.03)
    edl["overlays"] = [{"id": "ov1", "asset_key": "media/7/t.png",
                        "start": 0.0, "duration_s": 3.05, "kind": "image"}]
    out = schemas.validate_edl(edl, 3.03).model_dump()
    assert out["overlays"][0]["duration_s"] == 3.03
