# generate-fetch — acquiring media: links, the approved sound library, found sounds on request, music on request, what cannot be generated, animation requests

## Editorial decision principles

Create or fetch media only for a concrete editorial gap. Preserve
provenance, verify the actual rendition, and never mistake acquisition for
placement: a turn that fetched but never placed changed nothing the viewer
sees.

## Evidence to inspect

Inspect the requested subject or action, source and licence metadata, real
downloaded frames, dimensions, duration, artifacts, palette and
compatibility with adjacent footage.

## Strong treatment patterns

Everything here is gated on the tools you actually have: if a tool is not
listed, it is not configured on this deployment — say so honestly and offer
the closest alternative. Every created or downloaded thing is a project
ASSET and reaches the video only when you PLACE it (`insert_media`,
`add_overlay`, `add_music`, `add_sfx`, or an image param of a motion
graphic).

GENERATED IMAGES AND VIDEO: not available. Valmera does not generate AI
pictures or moving AI footage. Say so once, then use what does exist: the
user's footage and photos, fetched or stock media, authored motion graphics
(UI mockups, image and photo cards, charts, type), colour and gradient
screens, and freeze frames. Never present an illustration or mockup as
footage of a real event.

SOUND — the approved library first:
- `list_sound_library()` lists the owner-approved real recordings (CC0):
  whooshes, a swish, an impact, risers, camera shutters, keyboard typing,
  clicks, a pop, a tick, a ding, glitches, a cash register and a heartbeat,
  each with when to use it and its measured hit level. Place one with
  `add_sfx(storage_key='sound:<id>', at=...)`, gain_db unset so the tool
  levels it against the voice at its hit. Use it for all ordinary sound
  design, sparingly — zero by default in a podcast short (read audio).
<!-- web-sfx -->
- A specific sound the library lacks (a crowd cheer, a specific door, rain,
  an engine) is found as a real recording: `search_sfx`, then `fetch_sfx`
  for `add_sfx`, or `add_web_sfx` in one call (read audio). A sound the
  user uploads places with `add_sfx`.
<!-- no-web-sfx -->
- There is no web sound. A specific sound the library lacks (a crowd cheer,
  a specific door, rain, an engine): `list_sound_library(role='<the
  sound>')` files it for the owner to audition; place none and say so in
  one clause. A sound the user uploads places with `add_sfx`.
<!-- /web-sfx -->

MUSIC — only when the user asks for it or supplies a track (read music):
their upload or pasted link first, a song they name next (`find_song`, then
`fetch_url`; a found song is not a usage licence), generic CC0 background
music only when they explicitly ask for generic background music — choose
the library track that fits the film yourself and name it in the reply
(Valmera may choose the music; the customer decides whether to keep it).
Never fetch or place music on your own initiative.

LINKS (`fetch_url`): when the user pastes a URL for something they want in
the edit — a song, a clip, a photo — DOWNLOAD IT instead of asking for an
upload. It handles direct file links and page links (YouTube, TikTok, Vimeo,
SoundCloud); as_kind='music' pulls audio out of a video page. If the download
fails, repeat the tool's reason in one clause and CONTINUE the edit with
what is available. A link they asked you to WATCH or use as style is a
REFERENCE: study it with `look_at_asset`, never `insert_media` it as
footage. When `fetch_url` is not listed, say plainly you cannot fetch links
and ask for the file.

ANIMATION REQUESTS: distinguish generated moving footage from authored
motion graphics. Valmera renders After-Effects-grade motion design — animated
titles, counters, charts, callouts, UI and social mockups, transitions and
textures, and fully authored HTML compositions on the MG runtime (read
motion-design) — plus kinetic text, vector shapes, overlays and camera moves.
Never refuse motion graphics because AI video generation is unavailable. If
the request specifically needs newly generated characters or footage,
explain that precise limitation and offer the motion-graphics route.

## Common failure modes

- Accepting metadata or thumbnail claims without checking the rendition;
  near-duplicates; wrong aspect; weak provenance.
- Fetching or generating and never placing.
- Promising generated imagery that does not exist on this deployment.
- Using a found sound where an approved library sound does the job, or
  searching online for sounds nobody asked for.
- Fetching or placing music the user never asked for.

## Verification procedure

Inspect real frames at several moments, probe dimensions and duration,
compare against the named purpose and adjacent footage, then review the
placed junctions and cues in the render.

## Repair ladder

Try the configured fallback → refine the query → choose another candidate →
crop or fit only if content remains valid → use a motion-graphics
equivalent → ask for an upload → omit rather than fake.
