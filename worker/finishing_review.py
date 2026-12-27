"""Cheap, version-specific finishing evidence for every editorial decision.

This does not certify unseen pixels, lock tools, or erase a review finding.
It keeps known repairs in front of the editor while a new version awaits review.

Only real defects (quality_verifier ERROR findings) are presented as repairs.
Taste notes and other craft heuristics are presented separately, labelled
"advisory: keep if intentional": a premium edit that deliberately carries
dense camera, type and sound design must be able to finish without arguing
with them.
"""
import jump_cut_report
import quality_verifier
import taste
from timeline import Timeline


DIRECTIVE_PREFIX = "CURRENT FINISHING EVIDENCE:"
ADVISORY_LIMIT = 3


def _deterministic(ctx, edl, index):
    return quality_verifier.deterministic_findings(
        edl, index, request_text=quality_verifier.request_text_for(ctx),
        media_keys=getattr(ctx, "request_media_keys", None))


def current_findings(ctx, row):
    """Blocking (real-defect) lines for this exact EDL version."""
    edl = row.get("json") or {}
    index = getattr(ctx, "index", None) or {}
    findings = [r["message"] for r in _deterministic(ctx, edl, index)
                if quality_verifier.is_blocking(r)]
    return list(dict.fromkeys(findings))


def advisory_findings(ctx, row):
    """Craft notes for this EDL version: taste audit plus advisory checks."""
    edl = row.get("json") or {}
    index = getattr(ctx, "index", None) or {}
    video = index.get("video") or {}
    cache = getattr(ctx, "_jumpcut_faces", None) or {}
    findings = taste.critique(
        edl, index, Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                             edl.get("speed") or []),
        src_w=video.get("width"), src_h=video.get("height"),
        user_asked=quality_verifier.request_text_for(ctx),
        # the frames render_preview measured for its jump-cut note, read
        # back without decoding anything new
        measure=lambda src_t: cache.get(round(float(src_t), 2)),
        pop=jump_cut_report.cached_pop(ctx))
    findings += [r["message"] for r in _deterministic(ctx, edl, index)
                 if not quality_verifier.is_blocking(r)]
    return list(dict.fromkeys(findings))


def _advisory_block(lines):
    if not lines:
        return ""
    return ("\nAdvisory craft notes (" + quality_verifier.ADVISORY_LABEL
            + "; they never block completion or export):\n- "
            + "\n- ".join(s[:400] for s in lines[:ADVISORY_LIMIT]))


OPEN_LIMIT = 10


def open_request_lines(ctx):
    """The request's asks not yet seen done on a render, from the ask ledger and its last check
    (score/asks.py), and each named picture with what its search found. [] when the ledger has
    nothing open or there is no ledger. Information for the editor, never a gate."""
    ledger = getattr(ctx, "ask_ledger", None) or {}
    rows = [a for a in ledger.get("asks") or [] if isinstance(a, dict) and a.get("id")]
    if not rows:
        return []
    verdict = getattr(ctx, "ask_verdict", None) or {}
    states = {r.get("id"): r for r in verdict.get("asks") or [] if isinstance(r, dict)}
    pictures = {p.get("id"): p for p in ledger.get("required_pictures") or [] if isinstance(p, dict)}
    order = {"not_done": 0, "partly": 1, "cannot_tell": 2}
    lines = []
    for a in rows:
        got = states.get(a["id"])
        state = (got or {}).get("state") or "not checked yet: make it if it is not on the film"
        if state == "done":
            continue
        line = f"{a['id']} ({state}): {str(a.get('want') or a.get('said') or '')[:200]}"
        p = pictures.get(a["id"])
        if p and p.get("supply"):
            line += f" [search: {str(p['supply'])[:260]}]"
        lines.append((order.get(state, 3), line))
    lines.sort(key=lambda item: item[0])
    out = [line for _, line in lines[:OPEN_LIMIT]]
    if len(lines) > OPEN_LIMIT:
        out.append(f"and {len(lines) - OPEN_LIMIT} more open ask(s) in the ledger")
    return out


def directive(ctx):
    if not getattr(ctx, "versions_written", None):
        return None
    row = ctx.latest_edl()
    version = int(row["version"])
    records = getattr(ctx, "verification_records", None) or {}
    current = records.get(version) or records.get(str(version)) or {}
    fresh = current_findings(ctx, row)
    # A justified finding remains visible in history, but must not be
    # reintroduced as an open repair for this same immutable version.
    resolved = {r.get("message") for r in current.get("findings") or []}
    resolved -= {r.get("message") for r in current.get("unresolved_findings") or []}
    fresh = [line for line in fresh if line not in resolved]
    lines = list(fresh)
    lines += [str(r.get("message") or r) for r in current.get("unresolved_findings") or []
              if r.get("code") != "complete_preview_missing"
              and quality_verifier.is_blocking(r)]
    lines = list(dict.fromkeys(lines))
    header = f"{DIRECTIVE_PREFIX} EDL v{version}. "
    try:
        advisories = [line for line in advisory_findings(ctx, row)
                      if line not in lines]
    except Exception:
        advisories = []
    if lines:
        return (header + "Repair these current findings before optional polish or another full encode:\n- "
                + "\n- ".join(s[:1000] for s in lines[:8])
                + "\nChoose the smallest targeted edit. A metadata finding does "
                  "not require inspecting every source again. Preserve shots and audio that already "
                  "passed. Once repaired, render and verify the new version. If direct evidence shows "
                  "a false positive, use justify_verification_findings; never claim an unchecked pass."
                + _advisory_block(advisories))
    if (current.get("status") in {"passed", "justified"}
            and current.get("complete_preview_passed") is True):
        still = open_request_lines(ctx)
        if still:
            # #77 (p6942, p6945, 26 Dec): "finish now" came right after a passed render with the
            # brief's main ask (news footage) not attempted, and the editor replied at once. The
            # render's pass is about its pixels, not about the request.
            return (header + "The complete preview and its verification passed: that is the picture "
                    "and sound of this version, not the customer's request. Still open in the request:\n- "
                    + "\n- ".join(still)
                    + "\nMake each of these with the tool that makes it, then render once. One that no "
                      "tool can make goes in the reply with what was tried and what was found.")
        return (header + "The complete preview and its verification passed. If the customer's requested "
                "work is fulfilled, finish now with the saved result. Do not invent extra polish or "
                "reopen passed work merely to use more tools. An actual remaining user requirement "
                "still takes precedence.")
    reviewed = [(int(v), r) for v, r in records.items()
                if int(v) < version and r.get("complete_preview_passed")]
    if reviewed:
        previous_version, previous = max(reviewed, key=lambda item: item[0])
        unresolved = [r for r in previous.get("unresolved_findings") or []
                      if quality_verifier.is_blocking(r)]
        if unresolved:
            return (header + f"Not yet verified. The last complete review was v{previous_version}:\n- "
                    + "\n- ".join(str(r.get("message") or r)[:1000] for r in unresolved[:6])
                    + "\nThese are prior-version findings, not proof about current pixels. Confirm the "
                      "targeted repairs with one current preview. Do not restart broad research or "
                      "change unrelated passed work while verification is pending."
                    + _advisory_block(advisories))
    if advisories:
        # Before a complete preview there is no evidence either way: saying
        # "no blocking finding" here would read as permission to finish.
        if current.get("complete_preview_passed") is True:
            status = "No blocking finding is open for this version."
        else:
            status = ("This version has not been verified yet (render a "
                      "complete preview).")
        return header + status + _advisory_block(advisories)
    return None


def refresh(ctx, messages, preserve_prefix=False):
    # Grok keeps an append-only prefix for caching. Each changed status
    # explicitly supersedes prior versions; unchanged status adds no tokens.
    previous = [m["content"] for m in messages if (
        m.get("role") == "system" and isinstance(m.get("content"), str)
        and m["content"].startswith(DIRECTIVE_PREFIX))]
    if not preserve_prefix:
        messages[:] = [m for m in messages if not (
            m.get("role") == "system" and isinstance(m.get("content"), str)
            and m["content"].startswith(DIRECTIVE_PREFIX))]
    try:
        note = directive(ctx)
    except Exception as exc:
        # The real immutable render/verification gate remains authoritative.
        print(f"[finishing] preflight unavailable: {type(exc).__name__}", flush=True)
        return
    if preserve_prefix:
        if note is None and not previous:
            return
        note = (note or DIRECTIVE_PREFIX + " No current preflight findings. Current render verification still applies.")
        note += "\nThis current status supersedes every earlier finishing status in this conversation."
        if previous and previous[-1] == note:
            return
    if note:
        messages.append({"role": "system", "content": note})
