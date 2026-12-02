"""Words for scripts written without spaces (Thai, Lao, Khmer, Burmese,
Chinese, Japanese).

Transcribers return these languages as sub-word tokens (whisper splits them
per token, Deepgram per syllable), so captions showed fragments with vowel
signs detached from their consonants (p6484, #1897). This module rejoins
abutting tokens of such a script into one run and cuts the run at real word
boundaries with ICU's dictionary word break iterator, reached through the
JavaScript runtime the worker image already ships (Deno; Node on the Mac):
``Intl.Segmenter(granularity: "word")``. Without a runtime the run is cut
only at grapheme-cluster boundaries between the original tokens, so a mark
is never separated from its base.

Each new word's time comes from the tokens it covers: a token's characters
share its [t0, t1] linearly.
"""
import functools
import json
import os
import shutil
import subprocess

import regex

JOIN_MAX_GAP_S = 0.25

_NOSPACE = (
    (0x0E00, 0x0E7F),   # Thai
    (0x0E80, 0x0EFF),   # Lao
    (0x1000, 0x109F),   # Myanmar
    (0x1780, 0x17FF),   # Khmer
    (0x19E0, 0x19FF),   # Khmer symbols
    (0x3040, 0x30FF),   # Hiragana, Katakana
    (0x31F0, 0x31FF),   # Katakana extensions
    (0x3400, 0x4DBF),   # CJK extension A
    (0x4E00, 0x9FFF),   # CJK unified
    (0xF900, 0xFAFF),   # CJK compatibility
    (0xFF66, 0xFF9F),   # half-width Katakana
)
_JS = (
    "let d='';process.stdin.on('data',c=>d+=c).on('end',()=>{"
    "const r=JSON.parse(d).map(([l,t])=>{const s=new Intl.Segmenter(l||undefined,"
    "{granularity:'word'});return [...s.segment(t)].map(x=>[x.index,"
    "x.index+x.segment.length])});process.stdout.write(JSON.stringify(r))})")
_DENO_JS = (
    "const d=new TextDecoder().decode(await new Response(Deno.stdin.readable)"
    ".arrayBuffer());const r=JSON.parse(d).map(([l,t])=>{const s=new "
    "Intl.Segmenter(l||undefined,{granularity:'word'});return [...s.segment(t)]"
    ".map(x=>[x.index,x.index+x.segment.length])});"
    "await Deno.stdout.write(new TextEncoder().encode(JSON.stringify(r)))")
_MAC_NODE = "/Users/masaoodi/.openclaw/tools/node-v24.19.0/bin/node"


def _nospace_char(ch):
    o = ord(ch)
    return any(a <= o <= b for a, b in _NOSPACE)


def nospace(text):
    """True when ``text`` is a token of a script written without spaces:
    at least one letter of such a script and no space inside."""
    t = str(text or "")
    return bool(t) and not any(c.isspace() for c in t) and any(
        _nospace_char(c) for c in t)


@functools.lru_cache(maxsize=1)
def _runtime():
    deno = os.environ.get("VALMERA_DENO") or shutil.which("deno")
    if deno:
        return [deno, "eval", "--quiet", _DENO_JS]
    node = os.environ.get("VALMERA_NODE") or shutil.which("node") or (
        _MAC_NODE if os.path.exists(_MAC_NODE) else None)
    if node:
        return [node, "-e", _JS]
    return None


@functools.lru_cache(maxsize=512)
def _icu_bounds(lang, text):
    cmd = _runtime()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd, input=json.dumps([[lang, text]]),
                             capture_output=True, text=True, timeout=20)
        spans = json.loads(out.stdout)[0]
    except Exception:  # noqa: BLE001 - the grapheme cut still applies
        return None
    # Intl indices are UTF-16 code units; map them onto Python characters.
    units, pos = {}, 0
    for i, ch in enumerate(text):
        units[pos] = i
        pos += 2 if ord(ch) > 0xFFFF else 1
    units[pos] = len(text)
    try:
        return [(units[a], units[b]) for a, b in spans]
    except KeyError:
        return None


def _grapheme_bounds(text, token_edges):
    """Cut ``text`` only where an original token edge is also a grapheme
    cluster edge: a token that began with a combining mark rejoins the one
    before it."""
    edges = {0}
    pos = 0
    for g in regex.findall(r"\X", text):
        pos += len(g)
        edges.add(pos)
    cuts = sorted({e for e in token_edges if e in edges} | {0, len(text)})
    return list(zip(cuts, cuts[1:]))


def _abuts(prev, cur):
    if cur.get("brk"):
        return False
    try:
        if float(cur["t0"]) - float(prev["t1"]) > JOIN_MAX_GAP_S:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    s1, s0 = prev.get("src_t1"), cur.get("src_t0")
    if isinstance(s1, (int, float)) and isinstance(s0, (int, float)) \
            and s0 - s1 > JOIN_MAX_GAP_S:
        return False
    return True


def _resegment(run, lang):
    text = "".join(str(w["w"]) for w in run)
    clock = {}
    for key in ("t0", "src_t0"):
        if all(isinstance(w.get(key), (int, float)) for w in run):
            clock[key] = key.replace("0", "1")
    starts, ends, owner = [], [], []
    edges = []
    for i, w in enumerate(run):
        n = len(str(w["w"]))
        edges.append(len(starts))
        for k in range(n):
            starts.append({a: float(w[a]) + (float(w[b]) - float(w[a])) * k / n
                           for a, b in clock.items()})
            ends.append({b: float(w[a]) + (float(w[b]) - float(w[a])) * (k + 1) / n
                         for a, b in clock.items()})
            owner.append(i)
    edges.append(len(text))
    bounds = _icu_bounds(lang or "", text) or _grapheme_bounds(text, edges)
    out = []
    for a, b in bounds:
        piece = text[a:b]
        if not piece.strip():
            continue
        first = run[owner[a]]
        word = dict(first, w=piece, **starts[a], **ends[b - 1])
        covered = sorted({owner[k] for k in range(a, b)})
        word["parts"] = [run[k]["w"] for k in covered]
        conf = [run[k].get("confidence") for k in covered
                if isinstance(run[k].get("confidence"), (int, float))]
        if conf:
            word["confidence"] = min(conf)
        out.append(word)
    return out


def regroup(words, lang=None):
    """``words`` with every abutting run of no-space-script tokens rejoined
    and cut at real word boundaries. Returns ``words`` itself when nothing
    changes."""
    if not words or not any(nospace(w.get("w")) for w in words):
        return words
    out, changed, run = [], False, []

    def flush():
        nonlocal changed
        if len(run) > 1:
            new = _resegment(run, lang)
            if [w["w"] for w in new] != [w["w"] for w in run]:
                changed = True
                out.extend(new)
                run.clear()
                return
        out.extend(run)
        run.clear()

    for w in words:
        if nospace(w.get("w")) and (not run or _abuts(run[-1], w)):
            run.append(w)
            continue
        flush()
        if nospace(w.get("w")):
            run.append(w)
        else:
            out.append(w)
    flush()
    return out if changed else words



_CLASS = "[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in _NOSPACE) + "]"
_SPACE_BETWEEN = regex.compile(
    "(" + _CLASS + r"\p{M}*)((?:\{[^}]*\})*) ((?:\{[^}]*\})*)(?=" + _CLASS + ")")


def unspace(text):
    """``text`` (ASS event text, override tags allowed) without the space a
    word-by-word join put between two words of a script written without
    spaces; every other space stays."""
    if not text or not any(_nospace_char(c) for c in text):
        return text
    return _SPACE_BETWEEN.sub(r"\1\2\3", text)
