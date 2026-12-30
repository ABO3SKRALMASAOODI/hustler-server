"""Versions: put an earlier film back exactly.

#1697 (p5968, 20 Nov 2026): "the latest one is too dark, go back to the one
before" was answered with three new grades and "I could not match the
earlier version's exact look". Every version is in history; this lands one.
"""

import json

import db as dbx

DEPARTMENT = "direction"


def _request_versions(ctx):
    """[(job id, version before, version after)] of the earlier requests on
    this project that changed the film, oldest first (the current request
    left out). Never raises: [] when the receipts can't be read."""
    try:
        _rows, jobs = ctx.db.run(dbx.edl_lineage, ctx.project_id, 2)
    except Exception:  # noqa: BLE001
        return []
    me = (getattr(ctx, "job", None) or {}).get("id")
    out = []
    for j in jobs or []:
        get = j.get if isinstance(j, dict) else (lambda k, _j=j: {
            "id": _j[0], "before_version": _j[2], "after_version": _j[3]}[k])
        try:
            jid, lo, hi = get("id"), int(get("before_version")), int(get("after_version"))
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        if jid == me or hi <= lo:
            continue
        out.append((jid, lo, hi))
    return out


def restore_version(ctx, version=None, requests_back=1):
    """Put an earlier version of the film back exactly, as a new version.

    #1697 (p5968, 20 Nov): "the latest one is too dark, go back to the one
    before" was answered with three new grades and "I could not match the
    earlier version's exact look". The earlier version is in history; this
    lands it. ``version`` names one; otherwise ``requests_back`` counts the
    customer's requests: 1 = the film as it was before their last request
    (what "go back", "undo that", "the previous one" mean)."""
    current = ctx.latest_edl()
    target_v = None
    if version not in (None, "", 0):
        try:
            target_v = int(str(version).strip().lstrip("vV"))
        except (TypeError, ValueError):
            target_v = None
    how = ""
    if target_v is None:
        try:
            back = max(1, int(requests_back or 1))
        except (TypeError, ValueError):
            back = 1
        start = getattr(ctx, "turn_start_edl", None) or {}
        reqs = [r for r in _request_versions(ctx)
                if not start.get("version") or r[2] <= int(start["version"])]
        if reqs:
            pick = reqs[-min(back, len(reqs))]
            target_v = pick[1]
            how = (f" (the film before request {len(reqs) - min(back, len(reqs)) + 1}"
                   f" of {len(reqs)}, which made v{pick[1]} -> v{pick[2]})")
        else:
            try:
                hist = ctx.db.run(dbx.edl_history, ctx.project_id, back + 2)
            except Exception:  # noqa: BLE001
                hist = []
            older = [int(h["version"] if isinstance(h, dict) else h[0])
                     for h in hist or []]
            older = [v for v in older if v < int(current["version"])]
            if older:
                target_v = older[min(back, len(older)) - 1]
                how = " (the version before the current one)"
    if target_v is None:
        return ("NO CHANGE: this project has no earlier version to go back "
                f"to; the film is v{current['version']}.")
    if int(target_v) == int(current["version"]):
        return (f"NO CHANGE: v{target_v} is already the current film.")
    try:
        row = ctx.db.run(dbx.get_edl_version, ctx.project_id, int(target_v))
    except Exception:  # noqa: BLE001
        row = None
    if not row:
        try:
            hist = ctx.db.run(dbx.edl_history, ctx.project_id, 12)
        except Exception:  # noqa: BLE001
            hist = []
        have = ", ".join(f"v{h['version'] if isinstance(h, dict) else h[0]}"
                         for h in hist or [])
        return (f"NO CHANGE: v{target_v} is not in this project's history "
                f"(recent versions: {have or 'none'}); call restore_version "
                "with one of them.")
    restored = json.loads(json.dumps(row["json"] if isinstance(row, dict)
                                     else row[3]))
    res = ctx.write_edl(restored, f"restored v{target_v} exactly{how}")
    if res.startswith("NO CHANGE"):
        return (f"NO CHANGE: the current film already equals v{target_v}.")
    if not res.startswith("EDL v"):
        return res
    return (res + f"\nThe film is v{target_v} again, every layer as it was"
            f"{how}. Nothing was lost: v{current['version']}, the film before this, stays in "
            f"history and restore_version(version={current['version']}) puts it back. Render it, "
            "tell the customer which version they are looking at, and that you can put "
            f"v{current['version']} back whenever they want.")



def _ids(v):
    if isinstance(v, list):
        return {str(x.get("id")): x for x in v if isinstance(x, dict) and x.get("id")}
    return {}


def _region_words(p):
    out = []
    for r in (p.get("regions") or []):
        try:
            box = (f"{'moving ' if r.get('track') else ''}"
                   f"{'object' if r.get('fill') == 'box' else 'text'} box x {float(r['x']):.2f} "
                   f"y {float(r['y']):.2f} {float(r['w']):.2f}x{float(r['h']):.2f}")
        except (KeyError, TypeError, ValueError):
            box = "a box"
        if r.get("start") is not None and r.get("end") is not None:
            box += f" {float(r['start']):g}-{float(r['end']):g} s"
        out.append(box)
    return "; ".join(out)


def version_changes(prev, cur):
    """What one version changed against the one before it, in a few words
    (#3763, p6967: "keep the version with the gray streak so i can see it".
    The editor's history said only "v4 (agent)", so it could not tell which
    version held the erase that smeared the grey band, and asked instead of
    restoring). A measurement of the two documents, never of the request."""
    if not isinstance(cur, dict):
        return ""
    if not isinstance(prev, dict):
        return "the first edit"
    bits = []
    for key in sorted(set(prev) | set(cur)):
        if key.startswith("_") or prev.get(key) == cur.get(key):
            continue
        a, b = _ids(prev.get(key)), _ids(cur.get(key))
        one = key[:-2] if key.endswith("ches") else key[:-1] if key.endswith("s") else key
        if a or b:
            for i in b:
                if i not in a:
                    what = _region_words(b[i]) if key == "patches" else ""
                    bits.append(f"+{one} {i}"
                                + (f" ({what})" if what else ""))
            for i in a:
                if i not in b:
                    what = _region_words(a[i]) if key == "patches" else ""
                    bits.append(f"-{one} {i}"
                                + (f" ({what})" if what else ""))
            if all(i in a for i in b) and all(i in b for i in a):
                bits.append(f"changed {key}")
        else:
            bits.append(f"{'set' if key not in prev else 'removed' if key not in cur else 'changed'} {key}")
    return ", ".join(bits[:6]) + (" ..." if len(bits) > 6 else "")


def history_lines(rows):
    """'vN (by): what changed' for rows newest first (edl_history_json)."""
    rows = list(rows or [])
    out = []
    for k, h in enumerate(rows):
        get = h.get if isinstance(h, dict) else (lambda key, _h=h: {
            "version": _h[0], "created_by": _h[1], "json": _h[3]}[key])
        prev = rows[k + 1] if k + 1 < len(rows) else None
        pj = (prev.get("json") if isinstance(prev, dict) else prev[3]) if prev is not None else None
        what = version_changes(pj, get("json")) if prev is not None else ""
        out.append(f"v{get('version')} ({get('created_by')})" + (f": {what}" if what else ""))
    return out


TOOL_SPECS = {
    "restore_version": (restore_version, "Put an earlier version of the film "
                        "back EXACTLY, every layer as it was, as a new version. "
                        "Use it when the customer asks to go back, undo, "
                        "return to the previous/earlier one, or to see or keep an "
                        "earlier version: call it in that same turn, never ask "
                        "first. It loses nothing: the current film stays in history "
                        "and restore_version(version=N) brings it back. Never "
                        "rebuild a look you think matches. The EDL history in the "
                        "project state says what each version changed, so pick the "
                        "one they describe. requests_back=1 (default) is "
                        "the film before their last request; version=N "
                        "restores vN.", {
                            "version": {"type": "integer"},
                            "requests_back": {"type": "integer"}}),
}
WRITE_TOOLS = {"restore_version"}
COMPACT = {"restore_version": "Put an earlier version back exactly (go back, "
           "undo, the previous one): requests_back=1 is the film before the "
           "last request; version=N restores vN."}
