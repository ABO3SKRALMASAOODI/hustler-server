"""A reply never says "done" for an ask the film does not show (lane EDIT-SWITCH, 14 Nov 2026).

On the Gauntlet's replays of real requests (.valmera/week-1112/lanes/EDIT-MODEL/table.json),
gpt-5.5 told two customers their edit was done when the film said otherwise: p5518 "the watermark
is removed" with the logo still on her face and "VisionStory" still on her clothes, p5533 "the
background is dark, the dancers unchanged" over a box that dimmed the dancers. Haiku's reply on
p5533 claimed the backdrop dark like the curtain as well. Customers read the reply first and the
film second; a false "done" is the worst reply there is.

The product's own reply checks see the EDL (what was written), not the picture, and the ask
ledger's film check (score.asks) runs only where typed_asks is on. So before the reply is posted,
one call on the turn's own model and client looks at the rendered film's screening sheets (made by
the render itself) beside the customer's request and the drafted reply, and lists the reply's
claims of a change made or a thing kept that the frames clearly contradict, each with the reply's
exact words and the same point said truthfully in the reply's language. Those words are replaced
in the reply; nothing else in it changes. The model reads and judges; the code only swaps the
quoted text it was given. Fail-open: no frames, no answer or any error posts the draft as it was.
"""

import json
import time

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["claims"],
    "properties": {"claims": {"type": "array", "maxItems": 12, "items": {
        "type": "object", "additionalProperties": False,
        "required": ["quote", "status", "seen", "honest"],
        "properties": {
            "quote": {"type": "string", "description": (
                "The reply's whole sentence that makes this claim, copied exactly.")},
            "status": {"type": "string", "enum": ["shown", "contradicted", "cannot_tell"]},
            "seen": {"type": "string", "description": "What the frames show, with sheet and tile."},
            "honest": {"type": "string", "description": (
                "For contradicted: that whole sentence said truthfully (its true parts kept), in the "
                "reply's language and voice, plain, no apology. Otherwise empty.")},
        }}}},
}

SYSTEM = """You check a video editor's reply against the film it delivered, before the customer
reads it. You get the customer's request, the drafted reply, the list of what the edit holds and
when (pictures, clips, titles, effects, with their output seconds) and screening sheets of the
rendered film (tiles labelled with their output time). Tiles are samples: a short clip can fall
between them.

List each sentence of the reply that claims something the customer asked for was done (added,
removed, changed, fixed, kept untouched, left as it was). For each, look at the frames:
- shown: the frames show it or are consistent with it. Something the edit's list holds counts as
  added unless a tile INSIDE its own seconds shows it missing;
- contradicted: a tile clearly shows the opposite in the picture: what the reply says is removed or
  hidden is still visible; what it says is kept untouched (a person, the floor) is visibly dimmed,
  covered, cut or damaged; what it says is clean shows a smear or a patch; what it says was added
  is in neither the list nor any tile;
- cannot_tell: the frames cannot show it (sound, music, pacing, timing, a moment between tiles).
Never mark contradicted from a doubt, a matter of taste or something the reply already admits.
Sentences that say something was NOT done, questions and offers are not claims; leave them out.
For each contradicted claim write `honest`: that whole sentence told truthfully from what the film
shows (what is there now, what still shows, and where), its true parts kept, in the reply's
language and the editor's own plain voice. Use the record_reply_truth tool once."""


def _preview(ctx):
    preview = getattr(ctx, "last_preview", None) or {}
    try:
        version = ctx.latest_edl().get("version")
    except Exception:  # noqa: BLE001
        version = None
    if preview and str(preview.get("edl_version")) == str(version):
        return preview
    if version is None:
        return None
    from score import asks
    return asks.stored_preview(ctx, version)


def _what(it, names):
    key = str(it.get("asset_key") or it.get("storage_key") or "")
    if names.get(key):
        return names[key]
    credit = it.get("credit") if isinstance(it.get("credit"), dict) else {}
    page = str(credit.get("page_url") or "").rstrip("/").rsplit("/", 1)[-1]
    words = " ".join(w for w in page.split("-") if w and not w.isdigit())
    return (words or str(credit.get("title") or it.get("query") or it.get("text") or
                         it.get("template") or it.get("effect") or ""))[:80]


def items(ctx, edl):
    """What the edit holds and when, one line each: titles, pictures and clips over the film,
    region effects. The tiles sample the film; this says what lies between them."""
    from score import asks
    edl = edl if isinstance(edl, dict) else {}
    try:
        names = asks.asset_names(ctx, edl)
    except Exception:  # noqa: BLE001
        names = {}
    out = []

    def t(v):
        try:
            return f"{float(v):.1f}"
        except (TypeError, ValueError):
            return "?"
    for it in edl.get("overlays") or []:
        if isinstance(it, dict):
            end = (float(it.get("start") or 0) + float(it.get("duration_s") or 0)
                   if it.get("duration_s") is not None else it.get("end"))
            out.append(f"[{t(it.get('start'))}-{t(end)} s] {it.get('kind') or 'overlay'} over the "
                       f"film: {_what(it, names)}")
    for it in edl.get("inserts") or []:
        if isinstance(it, dict):
            a = it.get("at_output_s")
            b = (float(a) + float(it.get("duration_s") or 0)) if a is not None else None
            out.append(f"[{t(a)}-{t(b)} s] {it.get('kind') or 'insert'} cut in: {_what(it, names)}")
    for it in edl.get("fx") or []:
        if isinstance(it, dict):
            out.append(f"[{t(it.get('start'))}-{t(it.get('end'))} s] {it.get('type') or 'effect'}: "
                       f"{_what(it, names)}")
    for it in edl.get("texts") or []:
        if isinstance(it, dict):
            out.append(f"[{t(it.get('start'))}-{t(it.get('end'))} s] title: "
                       f"{str(it.get('text') or '')[:60]}")
    return "\n".join(out[:60]) or "no added pictures, clips, titles or effects"


def check(ctx, client, model, request_text, draft, limit=3, strict=False):
    """[{quote, status, seen, honest}] for the draft against the film, or None when it cannot be
    checked here. Records the call (llm.record) so it is metered with the request."""
    import llm
    from score import asks
    preview = _preview(ctx)
    if not preview and not strict:
        return None
    pages = asks.frame_pages(ctx, preview, limit=limit) if preview else []
    if not pages and not strict:
        return None
    try:
        edl = ctx.latest_edl().get("json")
    except Exception:  # noqa: BLE001
        edl = {}
    content = [{"type": "text", "text": "\n".join([
        "The customer's request:\n" + json.dumps(str(request_text or "")[:3000], ensure_ascii=False),
        # The honest lines are read by the customer: written in the language they typed, which the
        # ask ledger measured (18 Nov 2026, p5717: an English customer's reply gained a Ukrainian line).
        "Write every honest line in this language (the customer's, ISO code): "
        + str(((getattr(ctx, "ask_ledger", None) or {}).get("lang")) or "the drafted reply's language"),
        "The drafted reply:\n" + json.dumps(str(draft or "")[:3000], ensure_ascii=False),
        "What the edit holds, on the film's clock:\n" + items(ctx, edl)])}]
    for local, label in pages:
        content.append({"type": "text", "text": label})
        content.append(llm.image_part(local))
    tool = {"type": "function", "function": {
        "name": "record_reply_truth", "description": "Record the checked claims.",
        "parameters": SCHEMA, "strict": True}}
    system = SYSTEM
    if strict:
        system += ("\nThis text may be a question to the customer, but its claims of completed edits "
                   "still require evidence. For cannot_tell claims, supply an honest uncertainty line "
                   "in the customer's language too. No supplied frames means a visual completion "
                   "claim cannot be verified. For visual completion claims, the edit list records "
                   "intent, not proof: shown requires a rendered tile visibly supporting the "
                   "claim. A placement between sampled tiles is cannot_tell until inspected. "
                   "Preserve genuine questions and statements that an "
                   "edit was not made; those are not completion claims.")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
    t0 = time.monotonic()
    response = llm.create_with_dialect(
        client, model, messages, max_tokens=3000, tools=[tool],
        tool_choice={"type": "function", "function": {"name": "record_reply_truth"}})
    message = response.choices[0].message
    calls = list(message.tool_calls or [])
    llm.record("reply_truth", {"model": model, "pages": [label for _p, label in pages]},
               {"tool_calls": [{"name": c.function.name, "arguments": c.function.arguments}
                               for c in calls], "s": round(time.monotonic() - t0, 2)},
               getattr(response, "usage", None))
    if len(calls) != 1 or calls[0].function.name != "record_reply_truth":
        return None
    value = json.loads(calls[0].function.arguments or "{}")
    rows = value.get("claims") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        return None
    rows = [r for r in rows if isinstance(r, dict) and r.get("status") in
            ("shown", "contradicted", "cannot_tell")]
    if strict and not pages:
        rows = [dict(r, status="cannot_tell") if r.get("status") == "shown" else r for r in rows]
    return rows


UNVERIFIED = "I couldn't verify the requested changes in the preview, so I can't confirm they're complete."


def _unverified(honesty, draft):
    """The check could not read the film: the request is recorded unverified for the ops loop and
    the editor's reply goes out as written. It is never replaced by a hedge (EDIT-CORE B1, 16 Nov
    2026: UNVERIFIED stood in for whole replies)."""
    if isinstance(honesty, dict):
        honesty["reply_truth_unverified"] = True
    return draft


def corrected(draft, rows, strict=False):
    """(reply, swapped): every claim the film CONTRADICTS has its sentence replaced by the honest
    line (what the frames show); an honest line whose quote is not verbatim in the draft is added
    after the first paragraph. A claim the frames cannot settle (cannot_tell) is not rewritten into
    an uncertainty line: it is recorded (swapped lists nothing for it) and the reply keeps it."""
    import reply_grounding
    text = str(draft or "")
    swapped, added = [], []
    for r in rows or []:
        if r.get("status") != "contradicted":
            continue
        quote = str(r.get("quote") or "").strip()
        honest = str(r.get("honest") or "").strip()
        if not honest:
            continue
        # the whole sentence that holds the quoted words, so a clause never leaves half a sentence
        whole = next((sent for sent in reply_grounding.sentences(text) if quote and quote in sent),
                     None)
        if whole:
            text = text.replace(whole, honest, 1)
            swapped.append(whole)
        elif quote and quote in text:
            text = text.replace(quote, honest, 1)
            swapped.append(quote)
        elif honest not in text:
            added.append(honest)
            swapped.append(quote or honest)
    if added:
        head, sep, tail = text.partition("\n\n")
        text = head.rstrip() + " " + " ".join(added) + (sep + tail if sep else "")
    return text, swapped


def enforce(ctx, client, model, request_text, draft, honesty=None, strict=False):
    """The draft with its contradicted claims told truthfully. Never raises."""
    if not draft or not str(draft).strip() or client is None or not model:
        return _unverified(honesty, draft) if strict else draft
    try:
        rows = check(ctx, client, model, request_text, draft, **({"strict": True} if strict else {}))
    except Exception as exc:  # noqa: BLE001 - an unchecked reply goes out as drafted
        print(f"[reply-truth] check skipped: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return _unverified(honesty, draft) if strict else draft
    if rows is None and strict:
        return _unverified(honesty, draft)
    if not rows:
        return draft
    text, swapped = corrected(draft, rows, strict=strict)
    if strict and isinstance(honesty, dict) and any(r.get("status") == "cannot_tell" for r in rows):
        honesty["reply_truth_unverified"] = True
    if isinstance(honesty, dict):
        honesty["reply_truth"] = {
            "claims": len(rows),
            "contradicted": [{"quote": str(r.get("quote") or "")[:160],
                              "seen": str(r.get("seen") or "")[:200]}
                             for r in rows if r.get("status") == "contradicted"][:6]}
    if swapped:
        job = (getattr(ctx, "job", None) or {}).get("id")
        print(f"[reply-truth] job {job}: {len(swapped)} claim(s) the film contradicts, told "
              "truthfully", flush=True)
    return text


def first_cut_summary(preview, source_seconds=None, source_video=None):
    """Use the delivered player's runtime. Plan cuts, fetched assets and EDL
    cues cannot establish the images or sounds in that encoded file."""
    seconds = round(float(preview.get("duration_s") or 0))
    picture = preview.get("picture_qc") or {}
    moments = sorted(picture.get("visible_title_moments") or [], key=lambda row: row["start"])
    lines = []
    if moments:
        # The two lines of a title share a gesture and a time. Count ticks
        # describe a changing value, so never quote one as a settled fact.
        titles = [m for m in moments if m["start"] < 1 and m.get("role", "title") == "title" and not m["group"].startswith("tx.cap.")
                  and not any(p.startswith("counter") for p in m["group"].split("."))]
        if titles:
            head = titles[0]
            lines = list(dict.fromkeys(m["text"] for m in titles
                         if m["group"] == head["group"]))
    else:
        lines = (picture.get("visible_titles") or [])[:2]
    facts = []
    if lines:
        facts.append("The title reads “" + " / ".join(lines) + "”")
    source = source_video or {}
    if ((source.get("width") or 0) > (source.get("height") or 0) > 0
            and 0 < (preview.get("width") or 0) < (preview.get("height") or 0)):
        window = (preview.get("craft_report") or {}).get("window_share")
        if window is not None and window >= .01:
            facts.append(f"The picture plays in a window over a blurred backdrop for {round(100*window)}% of the cut")
        else:
            facts.append("I reframed the landscape footage for a portrait screen")
    if seconds and source_seconds and round(source_seconds) > seconds + 1:
        facts.append(f"I cut the {round(source_seconds)} seconds of footage to {seconds} seconds")
    elif seconds:
        facts.append(f"The cut runs {seconds} seconds")
    sound = preview.get("craft_report") or {}
    if sound.get("music_present"):
        facts.append("There’s a music bed under the footage")
    accents = sound.get("audible_accents") or []
    if accents:
        heard = [f"the {cue['role']} at {cue['at']:.2f} seconds" for cue in accents[:2]]
        facts.append("You can hear " + " and ".join(heard))
    return ". ".join(facts) or "Your edit is ready"
