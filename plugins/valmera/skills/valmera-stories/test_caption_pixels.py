import json
import os
import subprocess
import sys
from types import SimpleNamespace

import caption_pixels
import chain


def test_finish_repairs_missing_encoded_ink_and_caches_the_repaired_master(tmp_path):
    ff = os.environ.get("FFMPEG_BIN", "ffmpeg")
    path = str(tmp_path / "programme.mp4")
    subprocess.run([ff,"-v","error","-f","lavfi","-i","color=black:s=320x480:r=24:d=1",
                    "-f","lavfi","-i","sine=d=1","-c:a","aac","-c:v","libx264",path],check=True)
    scene = dict(l1=1, frame=[320,480], dur_f=24, fps=24, assets={}, spine=[], film={}, sound=[],
                 voices={"cap":dict(font="InterDisplay-Bold.ttf",px=30,track=0)},
                 items=[dict(k="shot",id="base",f=[0,24],pic="plate",plate={"c0":"#000000"}),
                        dict(k="word",role="cap",v="cap",id="word0",f=[2,17],on=2,
                             x=.15,y=.73,t="Blue governor",ink="#FFFFFF")])
    composed = tmp_path / "composed.json"
    composed.write_text(json.dumps(scene))
    final = str(tmp_path / "final.mp4")
    ctx = SimpleNamespace(supply=str(tmp_path),tmp=str(tmp_path))
    result,reused = chain.cached_finish(ctx,path,final,caption_scene=str(composed),accent=False)
    assert not reused
    assert result["finish"]["caption_pixels"] == dict(sampled=1,repaired=1,items=["word0"],unreadable=0)
    assert caption_pixels.repair(final,scene,ff)["repaired"] == 0
    assert chain.cached_finish(ctx,path,final,caption_scene=str(composed),accent=False) == (result,True)


def test_missing_caption_is_drawn_and_the_encoded_glyphs_are_measured(tmp_path):
    ff = os.environ.get("FFMPEG_BIN", "ffmpeg")
    path = str(tmp_path / "programme.mp4")
    subprocess.run([ff,"-v","error","-f","lavfi","-i","color=black:s=320x480:r=24:d=1",
                    "-c:v","libx264",path],check=True)
    scene = dict(frame=[320,480], dur_f=24, fps=24, voices={
        "cap":dict(font="InterDisplay-Bold.ttf",px=30,track=0)}, items=[dict(
            k="word",role="cap",v="cap",id="word0",f=[2,22],on=2,x=.15,y=.73,t="Blue governor",ink="#FFFFFF")])
    first = caption_pixels.repair(path,scene,ff)
    assert first == dict(sampled=1,repaired=1,items=["word0"],unreadable=0)
    assert caption_pixels.repair(path,scene,ff) == dict(sampled=1,repaired=0,items=[],unreadable=0)


def test_spoken_address_uses_the_authored_display_spelling_without_changing_source_clock():
    import film
    words = "Try it at valmera dot I O.".split()
    script = {"segments":[{"show":[{"text":"VALMERA.IO","word_i":3}]}]}
    clock = film.Clock(dict(duration=7,words=[dict(w=w,seg=0,start=i,end=i+1)
                                              for i,w in enumerate(words)]),script)
    display = film.written_addresses(clock,script)
    assert [w["w"] for w in display.words] == ["Try","it","at","valmera.io."]
    assert display.words[-1]["t1"] == clock.words[-1]["t1"]
    assert len(clock.words) == 7


def test_a_written_address_keeps_the_writers_phrase_lines():
    """26 Nov: merging the address first broke the phrase spans' word count, phrases_of gave None and every caption
    of the reel was re-chunked by the clock. The authored lines stay, the address on one word inside its phrase."""
    import film
    said = "Try it today. Go to valmera dot I O. It edits for you".split()
    script = {"segments":[{"phrases":[[0,3],[3,9],[9,13]],
                           "show":[{"text":"VALMERA.IO","word_i":5}]}]}
    clock = film.Clock(dict(duration=14,words=[dict(w=w,seg=0,start=i,end=i+.9) for i,w in enumerate(said)]),script)
    assert clock.phrases_of(script)
    display, lines = film.written_captions(clock, script)
    assert [text for _,_,text,_ in lines] == ["Try it today.", "Go to valmera.io.", "It edits for you"]
    assert [w["w"] for w in lines[1][3]] == ["Go","to","valmera.io."]
    assert lines[1][3][-1] is display.words[5] and lines[1][1] >= display.words[5]["t1"]
    assert lines[2][0] == display.words[6]["t0"]
    plain = {"segments":[{"phrases":[[0,3],[3,9],[9,13]]}]}
    assert film.written_captions(clock, plain) == (clock, clock.phrases_of(plain))


def test_a_long_film_is_sampled_in_bounded_passes(tmp_path, monkeypatch):
    """9 Dec m06: ffmpeg refuses a select() of ~300 eq() terms, so no sample came back and a good film stopped."""
    ff = os.environ.get("FFMPEG_BIN", "ffmpeg")
    path = str(tmp_path / "programme.mp4")
    subprocess.run([ff,"-v","error","-f","lavfi","-i","color=black:s=64x96:r=30:d=12",
                    "-c:v","libx264",path],check=True)
    frames = {f: [dict(k="word", v="cap", t="x", f=[f, f+1])] for f in range(2, 350, 1)}
    assert len(frames) > 300
    size = [64, 96]
    got = []
    for f, data in caption_pixels._sample_pass(path, sorted(frames)[:64], size, ff):
        got.append(f)
        assert len(data) == 32*48
    assert got == sorted(frames)[:64]
    seen = []
    real = caption_pixels._sample_pass

    def spy(film, wanted, size, ffmpeg):
        assert len(wanted) <= caption_pixels.SELECT_TERMS
        seen.extend(wanted)
        return real(film, wanted, size, ffmpeg)

    monkeypatch.setattr(caption_pixels, "_sample_pass", spy)
    monkeypatch.setattr(caption_pixels, "geometry", lambda it, size, f, sprite: ((0, 0), None))
    monkeypatch.setattr(caption_pixels, "visible", lambda frame, mask, pos: True)
    sprites = {("cap", "x"): None}
    assert caption_pixels.missing_ink(path, frames, sprites, size, ff) == []
    assert seen == sorted(frames)


def test_a_resumed_check_finds_the_scene_engine_without_the_render_step(tmp_path):
    """9 Dec m02/m06: a short resumed at the check stage died with No module named 'scene' on every try."""
    here = os.path.dirname(os.path.abspath(__file__))
    code = ("import sys; sys.path[:] = [p for p in sys.path if not p.rstrip('/').endswith('/worker')]\n"
            f"sys.path.insert(0, {os.path.join(os.path.dirname(here), '_shell')!r})\n"
            f"sys.path.insert(0, {here!r})\n"
            "import chain, brand\n"
            "brand.put_worker_on_path()\n"
            "import caption_pixels\n"
            "print('ok', caption_pixels.A.__module__)\n")
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                       env=dict(os.environ, PYTHONPATH=""))
    assert r.returncode == 0 and "ok scene.plan" in r.stdout, r.stderr[-400:]
    bare = code.replace("brand.put_worker_on_path()\n", "")
    r = subprocess.run([sys.executable, "-I", "-c", bare], capture_output=True, text=True,
                       env=dict(os.environ, PYTHONPATH=""))
    assert r.returncode == 0 and "ok scene.plan" in r.stdout, r.stderr[-400:]
