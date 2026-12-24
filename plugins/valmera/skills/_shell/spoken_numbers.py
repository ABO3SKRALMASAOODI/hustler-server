"""Numerals in a spoken line written out as they are said, for the narrator only (on-screen text keeps its digits).

9 Dec 2026 (long-form run 12092205-1ec3d7): the writer kept names that carry a figure as they are printed ("Gemini 4",
"cytochrome P450") in `say`, the script check refused the whole script three times over one numeral, and a 12-20 minute
film stopped. A numeral in a spoken line is a text-format matter, not an error: this module writes it out the way it is
spoken ("Gemini four", "P four fifty", "two point five times", "nineteen seventy-three", "five billion dollars") and the
line is kept. A text format step on digits only; it never reads what a line means.

    say_numbers(text) -> text with no digit left
    speak_segment(seg) -> notes; rewrites seg["say"] in place, remaps seg["show"][*]["word_i"] to the new words, and
                          writes the emphasis and ledger words the same way
"""
import re

ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
SCALES = ((10 ** 12, "trillion"), (10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand"))
CURRENCY = {"$": "dollars", "€": "euros", "£": "pounds", "¥": "yen"}
SUFFIX_SCALE = {"k": "thousand", "K": "thousand", "M": "million", "B": "billion", "bn": "billion", "T": "trillion"}
SCALE_WORDS = {"thousand", "million", "billion", "trillion"}
ORD = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth",
       "twelve": "twelfth"}
NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+"
WHOLE = re.compile(rf"^(?P<cur>[$€£¥])?(?P<num>{NUM})(?P<suf>%|st|nd|rd|th|s|'s|x|×|k|K|M|B|bn|T)?$")
PIECE = re.compile(r"\d+(?:\.\d+)?|[^\W\d_]+|[^\w\s]|_")


def int_words(n):
    n = int(n)
    if n < 0:
        return "minus " + int_words(-n)
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("-" + ONES[n % 10] if n % 10 else "")
    if n < 1000:
        return ONES[n // 100] + " hundred" + (" " + int_words(n % 100) if n % 100 else "")
    for size, name in SCALES:
        if n >= size:
            head, rest = divmod(n, size)
            return int_words(head) + " " + name + (" " + int_words(rest) if rest else "")
    return str(n)


def year_words(n):
    """1973 -> nineteen seventy-three, 2005 -> two thousand five, 2026 -> twenty twenty-six, 1900 -> nineteen hundred"""
    if 2000 <= n <= 2009:
        return int_words(n)
    hi, lo = divmod(n, 100)
    if lo == 0:
        return int_words(hi) + " hundred"
    return int_words(hi) + " " + (("oh " + ONES[lo]) if lo < 10 else int_words(lo))


def ordinal(words):
    head, sep, last = words.rpartition("-") if "-" in words.split()[-1] else words.rpartition(" ")
    if last in ORD:
        last = ORD[last]
    elif last.endswith("y"):
        last = last[:-1] + "ieth"
    else:
        last += "th"
    return head + sep + last


def plural(words):
    """1990s -> nineteen nineties, 20s -> twenties"""
    head, sep, last = words.rpartition(" ")
    if "-" in last:
        h2, _, last = last.rpartition("-")
        head, sep = (head + sep + h2), "-"
    last = last[:-1] + "ies" if last.endswith("y") else last + "s"
    return head + sep + last


def number_words(num, year_ok=True):
    """'2.5' -> two point five, '1,000' -> one thousand, '2026' -> twenty twenty-six, '.5' -> point five"""
    whole, _, frac = num.replace(",", "").partition(".")
    if whole == "":
        out = "zero"
    elif year_ok and "," not in num and not frac and len(whole) == 4 and 1100 <= int(whole) <= 2099:
        out = year_words(int(whole))
    elif len(whole) > 1 and whole.startswith("0"):
        out = " ".join("oh" if d == "0" else ONES[int(d)] for d in whole)
    else:
        out = int_words(int(whole))
    if frac:
        out += " point " + " ".join(ONES[int(d)] for d in frac)
    return out


def code_words(digits):
    """The digits of a model or part name are said in pairs: P450 -> four fifty, H100 -> one hundred, 4090 -> forty ninety"""
    n = int(digits)
    if digits.startswith("0") and len(digits) > 1:
        return " ".join("oh" if d == "0" else ONES[int(d)] for d in digits)
    if len(digits) == 3 and n % 100:
        return ONES[n // 100] + " " + (("oh " + ONES[n % 100]) if n % 100 < 10 else int_words(n % 100))
    if len(digits) == 4 and n % 100:
        hi, lo = divmod(n, 100)
        return int_words(hi) + " " + (("oh " + ONES[lo]) if lo < 10 else int_words(lo))
    return int_words(n)


def _whole(core, nxt):
    """(words, takes_next) for a token that is one number with its sign and unit, else None"""
    m = WHOLE.match(core)
    if not m:
        return None
    cur, num, suf = m.group("cur"), m.group("num"), m.group("suf") or ""
    plain = not cur and not suf
    w = number_words(num, year_ok=plain or suf in ("s", "'s"))
    if suf in ("st", "nd", "rd", "th"):
        return ordinal(int_words(int(num.replace(",", "").split(".")[0] or 0))), False
    if suf in ("s", "'s"):
        return plural(w), False
    if suf == "%":
        w += " percent"
    elif suf in ("x", "×"):
        w += " times"
    elif suf in SUFFIX_SCALE:
        w += " " + SUFFIX_SCALE[suf]
    if cur:
        if suf in SUFFIX_SCALE:
            return w + " " + CURRENCY[cur], False
        if nxt and nxt.lower().strip(".,;:!?") in SCALE_WORDS:
            return w, True                    # "$5 billion": the currency is said after the scale word
        return w + " " + CURRENCY[cur], False
    return w, False


def _mixed(core):
    """A token where digits stand among letters and signs: P450, GPT-5, Llama-3.1, 24/7, 9:30, 2020-2025."""
    parts = PIECE.findall(core)
    out = []
    for k, p in enumerate(parts):
        prev = parts[k - 1] if k else ""
        nxt = parts[k + 1] if k + 1 < len(parts) else ""
        if p[0].isdigit():
            if prev.isalpha() or nxt.isalpha() or "." not in p and prev in (":",) or len(parts) > 1 and prev == "-" and k >= 2 and parts[k - 2].isalpha():
                out.append(code_words(p) if "." not in p else number_words(p, year_ok=False))
            else:
                out.append(number_words(p))
        elif p in ("-", "/", ":"):
            if prev[:1].isdigit() and nxt[:1].isdigit():
                out.append({"-": "to", "/": "", ":": ""}[p])
            elif p == "-":
                out.append("-" if prev.isalpha() and nxt.isalpha() else "")
            else:
                out.append("")
        elif p in ("s", "'s") and prev[:1].isdigit() and out:
            out[-1] = plural(out[-1])          # A100s -> A one hundreds
        elif p == "%":
            out.append("percent")
        elif p in CURRENCY:
            out.append("")
        elif p == "+":
            out.append("plus")
        elif p == "&":
            out.append("and")
        else:
            out.append(p)
    text = " ".join(x for x in out if x)
    return text.replace(" - ", "-")


def _token(tok, nxt):
    """(spoken token, takes_next) for one whitespace token"""
    if not any(c.isdigit() for c in tok):
        return tok, False
    lead = len(tok) - len(tok.lstrip("\"'“‘([{"))
    trail = len(tok) - len(tok.rstrip("\"'”’)]}.,;:!?…"))
    head, core, tail = tok[:lead], tok[lead:len(tok) - trail], tok[len(tok) - trail:]
    got = _whole(core, nxt)
    if got is None:
        words, takes = _mixed(core), False
    else:
        words, takes = got
    words = " ".join(words.split())
    left = "".join(ONES[int(c)] + " " if c.isdigit() else c for c in words).strip()   # nothing numeric survives
    return head + left + tail, takes


def say_tokens(text):
    """[(old word index, spoken words)] for every whitespace word of text, in order"""
    toks = str(text).split()
    out, carry = [], None
    for i, t in enumerate(toks):
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if carry:
            stripped = t.rstrip(".,;:!?")
            out.append((i, stripped + " " + carry + t[len(stripped):]))
            carry = None
            continue
        w, takes = _token(t, nxt)
        if takes:
            cur = next((c for c in t if c in CURRENCY), "$")
            carry = CURRENCY[cur]
        out.append((i, w))
    return out


def say_numbers(text):
    """The text with every numeral written out as it is said; a text with no digit comes back unchanged."""
    if not any(c.isdigit() for c in str(text)):
        return text
    return " ".join(w for _, w in say_tokens(text) if w)


def speak_segment(seg, field="say"):
    """Write out the numerals of seg[field] in place, keep each display item on the same spoken word, and write the
    emphasis and ledger words the same way. Returns a note per line changed (empty when the line had no digit)."""
    old = str(seg.get(field) or "")
    if not any(c.isdigit() for c in old):
        return []
    pairs = say_tokens(old)
    start, k = {}, 0
    for i, w in pairs:
        start[i] = k
        k += len(w.split())
    seg[field] = " ".join(w for _, w in pairs if w)
    for item in seg.get("show") or []:
        wi = item.get("word_i") if isinstance(item, dict) else None
        if isinstance(wi, int) and not isinstance(wi, bool) and wi in start:
            item["word_i"] = start[wi]
    if isinstance(seg.get("emphasis"), list):
        seg["emphasis"] = [say_numbers(e) if isinstance(e, str) else e for e in seg["emphasis"]]
    for t in seg.get("ticks") or []:
        if isinstance(t, dict) and isinstance(t.get("word"), str) and any(c.isdigit() for c in t["word"]):
            t["word"] = say_numbers(t["word"]).split()[0]
    return [f"{field} written as spoken: {old!r} -> {seg[field]!r}"]


def speak_segments(segments, field="say"):
    """speak_segment over a script's segments; the notes name each segment index"""
    notes = []
    for i, s in enumerate(segments or []):
        if isinstance(s, dict):
            notes += [f"segment {i}: {n}" for n in speak_segment(s, field)]
    return notes
