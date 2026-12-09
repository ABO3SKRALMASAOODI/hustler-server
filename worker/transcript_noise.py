"""Spans of a transcript that are not speech, measured on the recogniser's
own output (never on what the words mean).

#944, #2825, #2832 (p6699, p6700, 8 Dec): the recogniser's confidence did not
mark its own noise. A wordless product demo came back as 25 copies of one
Sinhala token at 0.92 (words up to 6.6 s long); an Arabic talking head had
two 1.4 s "words" of 110+ Kannada letters looping one syllable at 0.82-0.86,
ending in a broken character. Captions burned that noise and the editor,
handed it as the transcript, stopped instead of building from the pictures.

What is measured, per token:
  * letters per second far past any speech (a 110-letter token in 1.4 s);
  * a broken character (U+FFFD: the decoder cut a multibyte letter);
  * a syllable loop: the token's text compresses to a small share of itself;
and per run: the same token eight or more times in a row that is either most
of the transcript or made of second-long "words" (a decoder loop; a shouted
"sag sag sag ..." or ten "Oh."s at speech pace are speech and stay).
A word mistimed over a silence is a real word: never noise here.
"""

import unicodedata
import zlib

MAX_LETTERS_PER_S = 30.0     # fast speech is ~15-20 letters a second
LONG_TOKEN = 24              # letters before the rate and loop tests apply
LOOP_RATIO = 0.35            # compressed / raw at or under this is a loop
LOOP_RUN = 8                 # the same token this many times in a row
LOOP_WORD_S = 0.9            # ... of "words" this long on average
UNUSABLE_SHARE = 0.5         # noise over this share of the words: no speech


def _get(w, k):
    return w.get(k) if isinstance(w, dict) else getattr(w, k, None)


def _letters(text):
    # letters only: combining vowel signs (Thai, Indic) are not counted, so
    # a fast syllabic script is not read as too many letters a second
    return sum(1 for ch in str(text or "")
               if unicodedata.category(ch)[0] == "L")


def _norm(text):
    return "".join(ch for ch in str(text or "").lower()
                   if unicodedata.category(ch)[0] in ("L", "M", "N"))


def token_noise(w):
    """Why one word is not speech, or None."""
    text = str(_get(w, "w") or "")
    try:
        t0, t1 = float(_get(w, "t0")), float(_get(w, "t1"))
    except (TypeError, ValueError):
        return None
    dur = max(t1 - t0, 1e-3)
    if "�" in text:
        return "a broken character"
    n = _letters(text)
    if n >= LONG_TOKEN:
        if n / dur > MAX_LETTERS_PER_S:
            return f"{n} letters in {dur:.1f} s"
        raw = text.encode("utf-8")
        if len(zlib.compress(raw, 9)) <= LOOP_RATIO * len(raw):
            return "one syllable looping"
    return None


def _mean_len(run):
    try:
        return sum(float(_get(w, "t1")) - float(_get(w, "t0"))
                   for w in run) / max(1, len(run))
    except (TypeError, ValueError):
        return 0.0


def noise_words(words):
    """[(index, why)] of the words that are not speech."""
    words = list(words or [])
    out = {}
    for i, w in enumerate(words):
        why = token_noise(w)
        if why:
            out[i] = why
    i = 0
    while i < len(words):
        key = _norm(_get(words[i], "w"))
        j = i
        while j + 1 < len(words) and key and _norm(_get(words[j + 1], "w")) == key:
            j += 1
        n = j - i + 1
        if key and n >= LOOP_RUN and (2 * n >= len(words) or
                                      _mean_len(words[i:j + 1]) >= LOOP_WORD_S):
            for k in range(i, j + 1):
                out.setdefault(k, f"the same token {j - i + 1} times in a row")
        i = j + 1
    return sorted(out.items())


def noise_spans(words, pad=0.0):
    """Merged [(t0, t1, why)] source spans the transcript has as noise."""
    words = list(words or [])
    spans = []
    for i, why in noise_words(words):
        try:
            a = float(_get(words[i], "t0")) - pad
            b = float(_get(words[i], "t1")) + pad
        except (TypeError, ValueError):
            continue
        if spans and a <= spans[-1][1] + 0.05:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b), spans[-1][2])
        else:
            spans.append((max(0.0, a), b, why))
    return spans


def speech_words(words):
    """The words minus the measured noise (order kept)."""
    words = list(words or [])
    bad = {i for i, _ in noise_words(words)}
    if not bad:
        return words
    return [w for i, w in enumerate(words) if i not in bad]


def unusable(words):
    """The transcript is not speech at all: most of its words are noise."""
    words = list(words or [])
    if not words:
        return False
    return len(noise_words(words)) > UNUSABLE_SHARE * len(words)
