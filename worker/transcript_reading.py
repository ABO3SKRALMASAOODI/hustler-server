"""Read the words the recognizer doubted, in their sentence, before anything is captioned.

Whisper on Thai hears "ละเอียด" (detail) as the pieces "ละ" "ละ" "เย็ด" at 0.32-0.55 confidence, and the joined
caption printed an obscenity on a first film (p6338, round 5). Decoding the same seconds again with the same model
gives other wrong words ("ละที่เหยียบ", "ก็ได้ยังได้"): what fixes it is reading the sentence, the way a person
reading the transcript would. One model call reads every sentence that holds a doubted word and names the runs of
words that were mis-heard, with what was said.

What it changes: only a run that holds at least one word the recognizer itself doubted (confidence under DOUBT), and
only inside one sentence. The run becomes the said words over the run's own seconds, with no confidence (a corrected
word is unknown, transcript_confidence). Nothing else is touched. No model, or no answer, keeps the recognizer's
words. VALMERA_TRANSCRIPT_READING=0 turns it off.
"""
import json
import os

DOUBT = 0.6            # under this the recognizer itself was unsure of the word
LINES_PER_CALL = 60    # sentences read in one call
PURPOSE = "transcript_reading"

_SYSTEM = (
    "You proofread an automatic speech transcript. Each line is one spoken sentence, every word written as "
    "<id>:<word>. A word followed by ? was heard with low confidence. Find the runs of words the recognizer mis-heard "
    "and say what the speaker actually said, judging from the sentence, the topic and how the words sound. A run is "
    "consecutive ids on one line and must include at least one ? word. Keep the speaker's own words, slang and "
    "language; never translate, paraphrase, censor or improve the style; never change a word that already makes "
    "sense. Answer with a JSON array only: [{\"a\": first id, \"z\": last id, \"said\": \"the words said, in the "
    "transcript's script\"}]. An empty array when nothing was mis-heard.")


def on():
    return os.environ.get("VALMERA_TRANSCRIPT_READING", "1") != "0"


def _get(word, key, default=None):
    return word.get(key, default) if isinstance(word, dict) else getattr(word, key, default)


def _doubted(word):
    c = _get(word, "confidence")
    return isinstance(c, (int, float)) and c < DOUBT


def _lines(words, sentences):
    """[(first index, last index)] of the sentences holding a doubted word."""
    out = []
    for s in sentences or []:
        a, z = _get(s, "wi0"), _get(s, "wi1")
        if a is None or z is None:
            continue
        a, z = int(a), int(z)
        if 0 <= a <= z < len(words) and any(_doubted(words[i]) for i in range(a, z + 1)):
            out.append((a, z))
    return out


def _prompt(words, lines, language):
    rows = [f"Language: {language or 'unknown'}"]
    for n, (a, z) in enumerate(lines):
        rows.append(" ".join(f"{i}:{_get(words[i], 'w')}{'?' if _doubted(words[i]) else ''}" for i in range(a, z + 1)))
    return "\n".join(rows)


def _parse(text):
    if not text:
        return []
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        got = json.loads(text[start:end + 1])
    except ValueError:
        return []
    return [g for g in got if isinstance(g, dict)]


def apply(words, lines, fixes):
    """The words with each fix applied; (words, changes). A fix must name a run inside one read line that holds a
    doubted word."""
    owner = {i: (a, z) for a, z in lines for i in range(a, z + 1)}
    runs = []
    for f in fixes:
        try:
            a, z, said = int(f["a"]), int(f["z"]), str(f.get("said") or "").strip()
        except (KeyError, TypeError, ValueError):
            continue
        if not said or a > z or owner.get(a) is None or owner.get(a) != owner.get(z):
            continue
        if not any(_doubted(words[i]) for i in range(a, z + 1)):
            continue
        if said == " ".join(str(_get(words[i], "w")) for i in range(a, z + 1)) \
                or said == "".join(str(_get(words[i], "w")) for i in range(a, z + 1)):
            continue
        runs.append((a, z, said))
    runs.sort()
    out, changes, i = [], [], 0
    for a, z, said in runs:
        if a < i:
            continue                                   # two fixes of one word: the first stands
        out.extend(words[i:a])
        first, last = words[a], words[z]
        parts = said.split()
        t0, t1 = float(_get(first, "t0")), float(_get(last, "t1"))
        step = (t1 - t0) / len(parts)
        for k, part in enumerate(parts):
            fields = {"w": part, "t0": round(t0 + k * step, 3), "t1": round(t0 + (k + 1) * step, 3), "confidence": None}
            out.append(dict(first, **fields) if isinstance(first, dict) else first.model_copy(update=fields))
        changes.append({"t0": t0, "before": " ".join(str(_get(words[j], "w")) for j in range(a, z + 1)), "after": said})
        i = z + 1
    out.extend(words[i:])
    return out, changes


def read(words, sentences, language, warnings=None):
    """The transcript with mis-heard runs read in context. Never raises; any failure keeps the words."""
    if not on() or not words:
        return words
    try:
        lines = _lines(words, sentences)
        if not lines:
            return words
        import llm
        fixes = []
        for k in range(0, len(lines), LINES_PER_CALL):
            chunk = lines[k:k + LINES_PER_CALL]
            answer = llm.ask_text(_SYSTEM, _prompt(words, chunk, language), max_tokens=60 + 40 * len(chunk),
                                  temperature=0.0, purpose=PURPOSE)
            fixes.extend(_parse((answer or {}).get("text")))
        fixed, changes = apply(words, lines, fixes)
        if not changes:
            return words
        print(f"[transcript-reading] {len(changes)} mis-heard run(s) read in context", flush=True)
        llm.record(PURPOSE + "_changes", {"language": language}, {"changes": changes[:200]}, None)
        if warnings is not None:
            warnings.append(f"Read {len(changes)} mis-heard passage(s) of the transcript in context.")
        return fixed
    except Exception as exc:  # noqa: BLE001 - a proofreading pass never fails an index
        print(f"[transcript-reading] skipped: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return words
