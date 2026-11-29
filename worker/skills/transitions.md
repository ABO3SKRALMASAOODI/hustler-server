# transitions — motivated junctions, their optional sound, the styles and motion transitions, the jump-cut law

## Editorial decision principles

Premium reels mark every real turn with a designed junction — a whip, a
zoom-through, a flash, a light leak, a film burn, a glitch — and may give it
one sound from the approved library whose peak lands on the cut. Inside one
continuous take the cut stays hard, invisible and silent. A transition
expresses a motivated relationship across a real boundary; it never
decorates a jump cut.

- Motivated junctions: section turns, hook → body, B-roll in and out,
  location or speaker changes, chapter titles, the montage-to-face return.
- Hard cuts inside a take; a jump cut stays bare (fine by default) or,
  only where it is genuinely jarring, takes B-roll or a framing change (see
  zooms) — never a full-screen effect.
- A junction at a real turn may carry one library sound, counted in the
  short's sparse budget (a podcast short: zero by default, at most 1-2;
  elsewhere about one sound every 4–5 s at most, never the same sound twice
  within ~3 s). Ordinary cuts inside a conversation get none.
- Vary the junction vocabulary across a reel; never the same effect
  back-to-back on every boundary.

ZOOMS AND SOUND EFFECTS ARE OPTIONAL, NEVER RULES (owner, Oct 2026):
restraint is the default. Reach for a zoom or a sound only when a specific
moment needs it — a key word, a reveal, a genuinely jarring jump cut, a
real-world action shown — and zero is a fine answer. Never a zoom per cut,
a camera move per hero moment or a sound per landing or transition: used
where nothing calls for them they make an edit look childish.
SOUND EFFECTS IN A PODCAST OR TALKING SHORT DEFAULT TO ZERO (owner, Oct
2026): at most 1-2 per short, each on a structural moment (the payoff, a
real section change) with a visual partner within ~50 ms of its hit (a
graphic landing, a B-roll entry, a real-world action shown). Never a
reflexive opening whoosh, never a bright sound (ding, pop, click, shutter)
on the onset of a payoff or emphasis word, and never a literal sound pun: a
shutter on the word 'pictures', a cash register on the word 'money' when
nothing on screen is a payment. Leave gain_db unset: add_sfx levels each
library sound against the measured voice at its hit and reports where it
sits.

## Evidence to inspect

Inspect the program map and `get_shots` for real shot changes and insert
boundaries, adjacent shot content and motion direction, the semantic turns
in `get_kept_transcript`, music beats (`get_audio_analysis`), the junction
count `set_transitions` reports, and rendered junction frames with sound.

## Strong treatment patterns

ELEVATED / PREMIUM / CINEMATIC TRANSITIONS ("make the transitions more
elevated", "more premium", "smoother", "more professional"). What makes an
edit read as elevated is the CUT, chosen well, far more than an effect on
every join. The choices, with what each measurably does:

For an unobtrusive transition pass, call `set_transitions(style="smooth")`. It measures the outgoing and incoming pictures and the beat at each join. Use its per-join result to choose the preview times. An explicitly requested effect can then be placed at the particular join that needs it.

- Motivated hard cut — the default. 0 frames of overlap: each picture is
  whole on every frame. Cut ON the beat (`get_audio_analysis` beats) or ON
  an action (a hand lands, a head turns, a door closes) and it reads as
  designed. On a montage, re-timing cuts to the music is the biggest lift.
- Match cut — a hard cut between two shots that share a shape, a colour, a
  direction of motion or a framing (a circle to a circle, a pan left into a
  pan left). Find the pairs with `get_shots` and `look_at` on both sides;
  move the cut a few frames so the motion continues across it. No effect at
  all; it is the most "elevated" junction there is.
- Whip / speed ramp — energy across a real turn: `whip_left|right`
  (`set_transitions`, 0.15-0.3 s), or a speed ramp into the cut
  (`set_speed` 1.5-2x over the last 0.3-0.5 s of the outgoing shot, then
  normal on the incoming). Motion carries the eye through; nothing overlaps.
- Dip to black / white — a breath between sections (`fade_black` or
  `dip_black` 0.3-0.6 s; `dip_white` for bright, airy pieces). The two
  pictures never share a frame: no ghosting, ever, even on cuts baked into
  the upload.
- Light leak / flash — warmth or a pop at a section turn: the `light_leak`
  motion graphic (warm wash, 0.6-1 s) or `hit_flash` / `flash`
  (2-6 frames). Pairs with a warm, filmic look; one or two per minute.
- Cross-dissolve — the ONE style that shows both pictures at once for its
  whole length. 0.2-0.5 s on moving footage reads as a soft cut; 0.8-1.5 s
  only for photographs, time passing or a deliberate dreamy turn. Measured
  on p5873 (16 Nov): ten 1 s dissolves on a 35 s, 11-shot teaser kept two
  pictures on screen for 10 s (28% of the film) and the customer's own
  burned-in numerals floated translucent over the next shot: "ghosted".
  On a cut-together upload (cuts baked in, no footage past them) the
  fainter side holds its edge frame, so keep those dissolves short.

A good elevated pass on a montage: hard cuts re-timed to the beat, match
cuts where two shots rhyme, one dip or light leak at each real section turn,
at most one or two short dissolves where the mood softens. Read the
MEASURED line `set_junction` / `set_transitions` return (how much of the
film the windows cover, the shortest shot one sits in) and look at the
rendered frames ON each join before replying.

GLOBAL JUNCTION STYLES (`set_transitions`, duration-preserving, footage
never overlaps): dip_black (calm), dip_white (soft, bright), whip_left /
whip_right (fast directional smear with motion blur), zoom_punch (an
accelerating push whose momentum carries through the cut), glitch (RGB/noise
burst), flash (white pop peaking ON the cut). Fast reels: whip, zoom_punch
or flash at 0.15–0.3 s; calm or emotional: dip_black 0.3–0.5 s.

CROSS-DISSOLVES, SLIDES, FADE THROUGH BLACK: `set_junction(style='dissolve'|
'slide'|'film_strip'|'fade_black', duration=0.3-2)`, or
`set_transitions(style='dissolve', duration_s=1)`, which does the same. One call covers the whole film, or
`start`/`end` (program seconds) covers a range; never call it per cut. It
sees every change of picture the upload carries, measured on the pixels, so
a slideshow baked into one MP4 needs nothing else. Length and sound never
move: the outgoing picture holds while the next one comes in. A later call
on the same cuts replaces what is there; `style='none'` with a range or
`only='dissolve'` takes some off. Zooms that end or start on a transition
ease across it by themselves.

SLIDESHOWS: `add_filmstrip(start, end)` runs the pictures past horizontally,
two or more in view, each its own frame, in its own colour and aspect.
`set_photo_fill()` puts every picture with bars (a tall photo in a wide
frame, a wide one in a tall frame) over a blurred, enlarged copy of itself;
`set_photo_fill(start=, end=)` or `at=` does a range or one picture,
`mode='none'` undoes it. One call each. Neither is drawn by the Studio's
live draft: render a preview to see them.

PER-JUNCTION MOTION TRANSITIONS: to give one specific junction its own
treatment, place a motion graphic centred on that cut —
`flash_transition` (1–2 frame exposure pop), `light_leak` (warm wash across a
section turn), `glitch_burst` (RGB split on a tech or twist beat),
`film_burn` (cinematic section change) — with `add_motion_graphic`, starting
so its peak sits on the junction (read motion-design). They are silent
unless you pass `sfx=true`, which maps their sound roles onto the approved
library. Use them to vary the vocabulary: a light leak into the
story, a whip into B-roll, a flash on the reveal.

JUNCTION SOUND: `apply_look` places no sound unless it is called with
`transition_sounds=true` (only when the user asked for transition sounds);
when it did, its cues carry ids starting `look_tx` — read its receipt or
`get_edl` (sfx) first and adjust, move or remove those with
`set_audio_gain`, `move_sfx` or `remove_sfx` instead of stacking a second
sound. `set_transitions` adds no sound either; most junctions stay silent.
Where a real turn earns one, place it from the library
(`list_sound_library`):
`add_sfx(storage_key='sound:swish_1', at=...)` for a whip or
zoom punch, `sound:whoosh_soft_1` or `sound:whoosh_soft_2` into a slide, a
light leak or a reveal, `sound:glitch_1` under a deliberate glitch, and
`sound:impact_1` under a flash only when that junction is the payoff or the
single biggest landing (at most once per short). Put `at` ON the cut: the
tool starts each recording early by its measured peak so the peak lands
there (never pre-roll by hand). Leave gain_db unset: the tool levels it
against the measured voice at the cut (a swish or whoosh about 8 dB under
it) and reports where it sits. Give each cue a
`purpose` naming the junction. A run of junctions inside ~3 s gets one
sound, not one each.

THE JUMP-CUT LAW:
- After `cut_silences`, a single talking-head take has one junction per
  removed pause — often 40+ — and every one is a JUMP CUT inside the same
  continuous shot. Decorating each with a full-screen effect looks broken (a
  whip on all of them fires an effect every couple of seconds through
  footage that never changed scene). Leave jump cuts hard; where one pop
  is genuinely jarring, B-roll or alternating framing covers it — tight
  from that cut to the next, wide at the following one (read zooms; zooms
  are optional, never on every cut); keep `landing` zooms for real cuts
  between ideas.
- `set_transitions` defaults to scope='scene' and lands only on real shot
  changes and insert boundaries. READ THE RESULT — it says how many junctions
  it used ("7 of 45"); report THAT number, not the cut count.
- On a conversation (podcast, interview) the camera changes inside one
  exchange: scope='media' fires only where B-roll, a still or a card enters
  or leaves, and a look's base transition on a talking short already does.
- If nothing qualified, this footage is one continuous shot: the junction
  vocabulary then comes from per-junction motion transitions on the real
  section turns, chapter titles and B-roll entries. Use scope='every_cut'
  only when the user explicitly wants an effect on every cut.

CADENCE: a montage of nine far-apart clips has nine scene changes; a whip on
all nine inside 30 seconds is an effect every 3.3 s. Mix hard cuts on the
beat with a few designed junctions at the real turns. Read the cadence the
tool reports.

DEVICE JUNCTIONS (the fx layer; `suggest_devices` proposes them on real
cuts): a per-cut device for a real scene change — an iris from the face or
a glyph, a column wipe, box steps, a matte cut through the speaker's
silhouette, a datamosh smear, a whip, a hit flash. They are
duration-preserving (each side lends half the window from its own handles;
the audio is untouched) and silent. One junction family per section, never
on a jump cut inside one take, never inside the payoff hold. Prove each
with `proof_device` (junction integrity: the same frame count, identical
audio); read_skill devices says when each earns its place.

## Common failure modes

- Effects on jump cuts inside one take.
- Whoosh wars: a sound on every junction or jump cut, the same sound on
  junctions less than ~3 s apart, a whoosh whose peak lands after the cut,
  or two sounds on one junction because a look already placed one.
- One effect repeated mechanically on every boundary.
- Direction or energy that contradicts the footage (a whip against the
  motion, a glitch in a tender passage).
- A transition that delays the story's first words or covers a punchline.

## Verification procedure

Review every authored junction with dense rendered frames around the cut
and the AUDIO CHECK: it sits on a real turn, the motion reads clean, a
sound (when the junction earned one) peaks on the cut, the next shot's first
word is not swallowed, and the sequence of junction types varies.

## Repair ladder

Retime the sound to the cut → remove sounds the junction does not earn →
shorten or subdue → change direction or style
→ move to the real section turn → replace with a hard cut plus a framing
change → rescreen the sequence cadence.

## The customer's own words

When the customer names transitions, use those styles on the cuts of that stretch, mixed cut by cut with set_junction: "film strip" or "reel" is film_strip, "sliding" is slide_left/slide_right, "fade to black" is fade_black, "cross dissolve" is dissolve. Name each one they asked for at least where it fits; a near style is not that style.
