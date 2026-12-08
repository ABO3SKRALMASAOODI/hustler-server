"""Round 85 — the Russian reply, and the library the agent may not raid.

thevalmera@gmail.com, project 351 / session 456, Aug 4 2026. A silent 19s
576x1024 reel; the user's ONE message was English ("Make a nice edit for a
tiktok reel"); twenty tool steps later the reply arrived in Russian. The
system prompt's language rule (round 74's fix) was present and ignored — it
sat 9k tokens from the moment of writing, under a context full of foreign
on-screen text. So the anchor now travels WITH the request (a script note
appended to the user message) and a deterministic cross-script check rewrites
a flipped reply once (_enforce_reply_language), fail-open.

Same round: "50 Over The Speed Limit" (the model's pick that session) is
retired from the music library, and the whole synthesized SFX pack is retired
— retired means never listed, never advertised, never addable again, while
every EDL that already references the asset keeps rendering forever.
"""

import importlib
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_loop                                            # noqa: E402
import agent_prompt                                          # noqa: E402
import agent_tools                                           # noqa: E402
import llm                                                   # noqa: E402
import renderer                                              # noqa: E402



# ── script detection: measurements, not guesses ─────────────────────────

def test_dominant_script_reads_the_obvious_cases():
    assert agent_loop._dominant_script(
        "Make a nice edit for a tiktok reel") == "Latin"
    assert agent_loop._dominant_script(
        "Создан TikTok-рилс на 19 секунд с тёплой цветокоррекцией"
    ) == "Cyrillic"
    assert agent_loop._dominant_script("اجعل الفيديو أقصر من فضلك") == "Arabic"


def test_too_little_text_means_no_verdict():
    # An emoji or a two-letter "ok" must never anchor a language.
    assert agent_loop._dominant_script("👍") is None
    assert agent_loop._dominant_script("ok") is None
    assert agent_loop._dominant_script("") is None
    assert agent_loop._dominant_script(None) is None


def test_heavy_mix_returns_none_rather_than_a_coin_flip():
    assert agent_loop._dominant_script("привет hello привет hello") is None


# ── the anchor note travels with the user's message ──────────────────────

def test_language_note_names_the_script_and_bans_footage_text():
    note = agent_loop._reply_language_note(
        ["Make a nice edit for a tiktok reel"])
    assert "Latin script" in note
    assert "NEVER" in note and "footage" in note


def test_language_note_is_silent_when_there_is_nothing_to_measure():
    assert agent_loop._reply_language_note(["👍"]) == ""
    assert agent_loop._reply_language_note([]) == ""


# ── the reply-time check: session 456 replayed ───────────────────────────

_EN_USER = "Make a nice edit for a tiktok reel"
_RU_REPLY = ("Создан TikTok-рилс на 19,03 секунды: тёплая цветокоррекция, "
             "энергичный трек, два мягких зума и нормализация громкости.")
_EN_REPLY = ("19s TikTok reel: warm grade, an upbeat track, two soft "
             "zooms and social loudness. The fade-out is gone so it loops.")


def _ctx():
    return types.SimpleNamespace(job={"id": 1}, agent_model=None)


def _fake_resp(text):
    msg = types.SimpleNamespace(content=text)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=msg)], usage=None)


def test_the_russian_reply_is_rewritten_into_the_users_language(monkeypatch):
    calls = {}

    def fake_create(client, model, messages, **kw):
        # EDIT-CORE w4: the rewrite is a standalone translation; its system
        # line carries the flip, the draft is the user message.
        calls["prompt"] = messages[0]["content"]
        return _fake_resp(_EN_REPLY)

    monkeypatch.setattr(llm, "create_with_dialect", fake_create)
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    honesty = {}
    out = agent_loop._enforce_reply_language(
        _ctx(), None, [], [], _RU_REPLY, _EN_USER, honesty)
    assert out == _EN_REPLY
    assert honesty["language_flip"] == "Latin->Cyrillic"
    assert honesty["language_fixed"] is True
    assert "Cyrillic" in calls["prompt"]      # the correction names the flip


def test_a_matching_reply_is_never_touched(monkeypatch):
    def boom(*a, **kw):                        # any LLM call here is a bug
        raise AssertionError("no rewrite call belongs on a clean reply")
    monkeypatch.setattr(llm, "create_with_dialect", boom)
    honesty = {}
    out = agent_loop._enforce_reply_language(
        _ctx(), None, [], [], _EN_REPLY, _EN_USER, honesty)
    assert out == _EN_REPLY and honesty == {}
    # Same-script pair the other way round: a Russian user answered in Russian.
    out = agent_loop._enforce_reply_language(
        _ctx(), None, [], [], _RU_REPLY,
        "Сделай красивый монтаж для тиктока", honesty)
    assert out == _RU_REPLY and honesty == {}


def test_a_script_the_user_quoted_is_their_call(monkeypatch):
    monkeypatch.setattr(llm, "create_with_dialect",
                        lambda *a, **kw: _fake_resp(_EN_REPLY))
    honesty = {}
    user = 'Add a caption that says "Привет друзья" at the start'
    out = agent_loop._enforce_reply_language(
        _ctx(), None, [], [], _RU_REPLY, user, honesty)
    assert out == _RU_REPLY and honesty == {}


def test_a_failed_rewrite_fails_open(monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("provider down")
    monkeypatch.setattr(llm, "create_with_dialect", boom)
    honesty = {}
    out = agent_loop._enforce_reply_language(
        _ctx(), None, [], [], _RU_REPLY, _EN_USER, honesty)
    assert out == _RU_REPLY                    # posted as-is, never crashed
    assert honesty["language_flip"] == "Latin->Cyrillic"
    assert "language_fixed" not in honesty


def test_a_rewrite_that_still_flips_is_discarded(monkeypatch):
    monkeypatch.setattr(llm, "create_with_dialect",
                        lambda *a, **kw: _fake_resp(_RU_REPLY))
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    out = agent_loop._enforce_reply_language(
        _ctx(), None, [], [], _RU_REPLY, _EN_USER, {})
    assert out == _RU_REPLY                    # original, not a second flip


# ── the music library: a catalogue of storage objects, not a pack ────────

def test_music_library_is_a_whitelist_catalogue_not_a_bundled_pack():
    """2026-08-08: the bundled pack was deleted — its 24 tracks were copied
    to R2 under legacy-music/ and every EDL row rewritten to those plain
    storage keys, so nothing resolves `library:` ever again. 2026-10-09: the
    CATALOGUE came back (worker/music/manifest.json + licence records) so an
    autonomous edit can score a reel again; the audio stays out of git and
    every track's object is a literal legacy-music/ key in the manifest."""
    import music_library
    music_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "music")
    # gate.json (17 Nov 2026): the reference-grade bed gate's verdicts on the
    # 24 publisher files; text only, never audio.
    assert sorted(os.listdir(music_dir)) == [
        "LICENSES.md", "SOURCE_NOTES.md", "gate.json", "manifest.json"]
    rows = music_library.entries()
    assert len(rows) == 24
    assert all(r["storage_key"] == "legacy-music/" + r["file"] for r in rows)
    assert all(r["license"] == "CC0" for r in rows)
    # The retired track keeps its licence record but is never offered.
    assert "upbeat-50-over-the-speed-limit" not in {
        r["slug"] for r in music_library.catalog()}


def test_renderer_treats_every_music_key_as_a_storage_object():
    # The migrated legacy keys ride the ordinary fetch path — no scheme,
    # no special case, exactly one kind of music reference.
    seen = []
    out = renderer.music_source("legacy-music/hiphop-abducted.mp3",
                                lambda k: (seen.append(k), "/tmp/x.mp3")[1])
    assert out == "/tmp/x.mp3"
    assert seen == ["legacy-music/hiphop-abducted.mp3"]


# ── the SFX pack and AI sound generation: both deleted ───────────────────

def test_sfx_pack_and_generation_modules_are_gone():
    """2026-08-08: the bundled pack's 18 sounds were copied to R2 under
    legacy-sfx/ and every EDL reference rewritten to those plain keys;
    AI sound generation (eleven) went with it — synthesized one-shots
    read as uncanny under real footage. Real sounds are FETCHED now."""
    for mod in ("sfx_library", "bundled_library", "eleven"):
        sys.modules.pop(mod, None)
        with pytest.raises(ImportError):
            importlib.import_module(mod)
    assert not os.path.isdir(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "sfx"))


def test_stale_sfx_scheme_gets_the_honest_web_first_rejection(monkeypatch):
    import config
    monkeypatch.setattr(config, "WEB_SFX_ENABLED", False)

    class _Db:
        def run(self, *a, **k):
            return None

    class _Ctx:
        db = _Db()
        project_id = 1
    sound, err = agent_tools._resolve_sfx(_Ctx(), "sfx:whoosh")
    # Owner rule (Wave 0): the approved library first; the web only when
    # the owner turned web sounds on.
    assert sound is None and "list_sound_library" in err
    assert "search_sfx" not in err


def test_unreliable_music_chain_is_retired_but_sfx_search_is_advertised():
    for gone in ("list_sfx_library", "sound_design_pass", "generate_sfx",
                 "search_music", "fetch_music",
                 "research_music", "audition_music_candidates"):
        assert gone not in agent_tools.TOOLS
    assert "search_sfx" in agent_tools.TOOLS
    assert "fetch_sfx" in agent_tools.TOOLS
    # Web sounds are on by default (owner, 13 Nov 2026, #916) and leave the
    # live catalog only when WEB_SFX_ENABLED=0.
    import config
    assert config.WEB_SFX_ENABLED is True
    assert not agent_tools._tool_disabled("search_sfx")
    assert "search_sfx" in agent_prompt.project_state_block(
        "v", "idx", "edl", [], [])
    saved = config.WEB_SFX_ENABLED
    config.WEB_SFX_ENABLED = False
    try:
        assert agent_tools._tool_disabled("search_sfx")
        state = agent_prompt.project_state_block(
            "v", "idx", "edl", [], [])
        assert "search_sfx" not in state
    finally:
        config.WEB_SFX_ENABLED = saved
    assert "sound-effects pack" not in state
    assert "no generic catalog search" in state
    assert "search_music" not in state
    # The restored CC0 catalogue is advertised (its manifest ships).
    assert "list_music_library" in state and "add_library_music" in state


# ── repairs stay autonomous without hiding incomplete work ─────────────

def test_the_prompt_does_not_impose_an_arbitrary_repair_allowance():
    p = agent_prompt.system_prompt()
    assert "fails twice" not in p
    assert "stop retrying" not in p
    assert "There is no one-preview, one-repair" in p
    assert "as many tool calls and previews as genuinely help" in p
    assert "preserve the best valid version" in p.lower()


# ── round 91b: a short reply must not disable the language check ─────────
#
# _dominant_script needs a handful of letters to name a script, so the check
# measured the LAST user message only and a one-word answer measured nothing —
# it failed open and the flip went out. Real case, 2026-08-05 21:11: a user who
# had written "What happened", "How many pictures do you see" and "Enhance the
# video and make it look like a one that goes viral" replied "Sure" (four
# letters) and was answered in Russian.

RU_REPLY = ("Я проверил: красный «.io» находится на фиксированной "
            "Valmera-заставке, которую экспорт добавляет автоматически.")


def _users(*texts):
    return [{"role": "user", "content": t} for t in texts]


def test_a_four_letter_message_no_longer_blinds_the_check():
    # The message on its own is unmeasurable — that is the whole bug.
    assert agent_loop._dominant_script("Sure") is None
    # The conversation is not.
    history = _users("What happened", "How many pictures do you see",
                     "Enhance the video and make it look like a one that "
                     "goes viral", "Sure")
    joined = " ".join(m["content"] for m in history)
    assert agent_loop._dominant_script(joined) == "Latin"
    assert agent_loop._dominant_script(RU_REPLY, min_letters=10) == "Cyrillic"


def test_the_enforcement_reads_the_whole_conversation(monkeypatch):
    # A short "Sure" is measured with everything the customer typed before.
    ctx = _ctx()
    ctx.customer_texts = ["What happened", "How many pictures do you see",
                          "Enhance the video and make it look viral"]
    monkeypatch.setattr(llm, "create_with_dialect",
                        lambda *a, **kw: _fake_resp(_EN_REPLY))
    monkeypatch.setattr(llm, "record", lambda *a, **k: None)
    honesty = {}
    out = agent_loop._enforce_reply_language(
        ctx, None, [], [], _RU_REPLY, "Sure", honesty)
    assert out == _EN_REPLY and honesty["language_fixed"] is True


def test_a_user_who_writes_cyrillic_is_still_left_alone():
    ru = " ".join(["Привет, сделай монтаж покороче", "ок"])
    assert agent_loop._script_counts(ru).get("Cyrillic", 0) > 0
