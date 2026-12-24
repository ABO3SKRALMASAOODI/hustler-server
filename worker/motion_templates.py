"""Motion template registry: specs, parameter validation and render jobs.

Every library composition is one file in worker/motion/templates/<name>.html
whose first line is an HTML comment carrying its spec as JSON:

    <!--MG-SPEC {"title": "...", "category": "type", "description": "...",
       "params": {"text": {"type": "str", "required": true, "max": 120}, ...},
       "duration": 2.5, "layer": "above_captions", "sfx": [{"at": 0, "kind": "whoosh"}]} -->

The rest of the file is the composition body (style + markup + script)
driven by worker/motion/runtime.js. Keeping spec and composition together
means a template is added by dropping in one file.

Parameter types: str, text (multi-line), int, float, bool, color (#RRGGBB),
enum (``values``), list (of strings; ``max_items``/``max``), rows (list of
objects with string ``fields``; ``field_types`` {field: "number" | "flag" |
[values]} makes check_params refuse a value the template cannot read), asset
(a project storage key the renderer resolves to a local file served to the
page at ``assets/<param>``). A spec's ``also`` lists further categories it is
found under (list_motion_templates(category=...)).

``normalize_params`` is deliberately LENIENT (it runs inside validate_edl on
stored EDLs, so a template that later drops a parameter must not invalidate
old edits): unknown keys are dropped, numbers clamped, defaults filled.
``check_params`` is the STRICT counterpart used by write tools to tell the
editor exactly what it got wrong.
"""

import difflib
import json
import os
import re

import motion_engine

HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
_SPEC_RE = re.compile(r"^\s*<!--MG-SPEC\s+(\{.*?\})\s*-->", re.S)
HTML_SPEC = {
    "title": "Authored HTML motion graphic",
    "category": "custom",
    "description": ("Your own HTML/CSS/JS composition on the deterministic MG runtime. "
                    "Use when no library template expresses the idea."),
    "params": {},
    "duration": 3.0,
    "layer": "above_captions",
    "sfx": [],
}
_REGISTRY = {"mtime": None, "specs": {}}


def _load():
    d = motion_engine.TEMPLATES_DIR
    try:
        names = sorted(f for f in os.listdir(d) if f.endswith(".html"))
    except OSError:
        names = []
    stamp = tuple((n, os.stat(os.path.join(d, n)).st_mtime_ns) for n in names)
    if _REGISTRY["mtime"] == stamp:
        return _REGISTRY["specs"]
    specs = {}
    for n in names:
        path = os.path.join(d, n)
        with open(path, "r", encoding="utf-8") as f:
            head = f.read(12000)
        m = _SPEC_RE.match(head)
        if not m:
            continue
        try:
            spec = json.loads(m.group(1))
        except ValueError as e:
            raise RuntimeError(f"motion template {n}: bad MG-SPEC JSON ({e})")
        spec.setdefault("params", {})
        spec.setdefault("duration", 3.0)
        spec.setdefault("layer", "above_captions")
        spec.setdefault("sfx", [])
        spec["name"] = n[:-5]
        specs[n[:-5]] = spec
    _REGISTRY.update(mtime=stamp, specs=specs)
    return specs


def names():
    return sorted(_load())


def spec(name):
    if name == "html":
        return dict(HTML_SPEC, name="html")
    s = _load().get(name)
    if s is None:
        close = [n for n in names() if name and (name in n or n in name)][:5]
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        raise ValueError(f"unknown motion template '{name}'.{hint} "
                         f"Available: {', '.join(names())}, html")
    return s


def resolve(name):
    """(registered template name, note) for ``name``. A name that is not
    registered but matches exactly one registered template (one contains
    the other, else one close spelling) resolves to it and the note says so;
    otherwise the name comes back unchanged for spec() to word."""
    name = str(name or "").strip()
    if name == "html" or name in _load():
        return name, None
    all_names = names()
    close = [n for n in all_names if name and (name in n or n in name)]
    if len(close) != 1:
        import difflib
        close = difflib.get_close_matches(name, all_names, n=2, cutoff=.8) \
            if not close else close
    if len(close) == 1:
        return close[0], f"template '{name}' resolved to '{close[0]}'"
    return name, None


def adapt_params(name, params):
    """(params, notes): the caller's words carried onto the fields the
    template has. A required text field left empty takes the caller's
    longest text from a field the template does not have; other such texts
    fill the template's unset optional text fields in its own order where
    they fit that field's length. Decided from the registry's field types,
    never from field names."""
    if name == "html" or not isinstance(params, dict):
        return params, []
    try:
        fields = spec(name).get("params") or {}
    except ValueError:
        return params, []
    params = dict(params)
    spare = [k for k, v in params.items()
             if k not in fields and isinstance(v, str) and v.strip()]
    if not spare:
        return params, []
    spare.sort(key=lambda k: -len(params[k].strip()))
    notes = []

    def unset(key):
        v = params.get(key)
        return v is None or (isinstance(v, str) and not v.strip())

    def fits(key, value):
        mx = fields[key].get("max")
        return mx is None or len(value) <= int(mx)

    text_fields = [k for k, p in fields.items() if p.get("type", "str") == "str"]
    for key in [k for k in text_fields if fields[k].get("required")] + \
            [k for k in text_fields if not fields[k].get("required")]:
        if not spare or not unset(key):
            continue
        src = next((k for k in spare if fits(key, params[k].strip())), None)
        if src is None and fields[key].get("required"):
            src = spare[0]
        if src is None:
            continue
        spare.remove(src)
        value = params.pop(src).strip()
        mx = fields[key].get("max")
        params[key] = value[:int(mx)] if mx is not None else value
        notes.append(f"{src} → {key}")
    return params, notes


def persistent(item_or_name):
    """True for a PERSISTENT template (spec ``persistent``: the headline band
    of a card/letterbox layout): it holds for the program, yields its band
    to other graphics at render time (motion_layer.yield_windows), never
    hides a spoken word and is not a designed moment for the density and
    budget critics."""
    name = item_or_name.get("template") if isinstance(item_or_name, dict) \
        else item_or_name
    if not name or name == "html":
        return False
    try:
        return bool(spec(name).get("persistent"))
    except ValueError:
        return False


def categories(s):
    """A template's category and the others it also belongs to (spec
    ``also``): the headline, marker_text and counter are type too, and a
    list_motion_templates(category='type') that left them out sent editors
    to a second, unfiltered call."""
    return [s.get("category")] + [c for c in s.get("also") or [] if c != s.get("category")]


def catalog(category=None):
    """Compact list for tool descriptions / list_motion_templates."""
    out = []
    for n in names():
        s = _load()[n]
        if s.get("internal"):
            continue
        if category and category not in categories(s):
            continue
        params = {}
        for k, p in s["params"].items():
            d = {"type": p.get("type", "str")}
            for key in ("required", "default", "values", "min", "max", "max_items", "fields",
                        "field_types", "hint"):
                if key in p:
                    d[key] = p[key]
            params[k] = d
        row = {"name": n, "title": s.get("title", n), "category": s.get("category"),
               "description": s.get("description", ""), "duration": s.get("duration"),
               "layer": s.get("layer"), "params": params,
               "sfx": [c.get("kind") for c in s.get("sfx") or []]}
        if s.get("also"):
            row["also"] = list(s["also"])
        if s.get("persistent"):
            row["persistent"] = True
        out.append(row)
    return out


# A row field the template reads with JavaScript parseFloat: anything else
# ('xl', 'large') silently became the default size, so a lockup's 's'/'l'
# ladder rendered every row the same size (Oct 2026 run). A number may carry
# its unit ('0.5s', '1.6x'): the write stores the bare number, which the
# Python readers (motion_tools._cap_size_levels) parse the same way.
_ROW_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s*[sx]?$", re.I)
_ROW_FLAG = {"", "0", "1", "true", "false", "yes", "no", "y", "n", "on", "off"}


def _check_row(where, row, clean, fields, types):
    """Strict checks on one rows-param object (spec ``field_types``): no
    field the template never reads, a number where it reads a number, a
    flag where it reads one, and an enumerated field's value from its list.
    (The lenient path keeps an old EDL rendering exactly as before.)"""
    unknown = sorted(str(k) for k in row if k not in fields)
    if unknown:
        raise ValueError(f"{where} has no field(s) {unknown}; a row takes "
                         f"{', '.join(fields)}")
    for f, kind in types.items():
        val = clean.get(f, "")
        if not val:
            continue
        if kind == "number":
            if not _ROW_NUMBER.match(val):
                raise ValueError(f"{where}.{f} must be a number (e.g. 0.6, 1, 1.6), "
                                 f"not '{val}'")
            clean[f] = val.rstrip("sSxX").strip()
        if kind == "flag" and val.lower() not in _ROW_FLAG:
            raise ValueError(f"{where}.{f} must be 1 or 0 (true/false), not '{val}'")
        if isinstance(kind, list) and val.lower() not in kind:
            raise ValueError(f"{where}.{f} must be one of {kind}, not '{val}'")


def _row_text_field(fields):
    """The field a row's printed line lives in, for a row given as plain
    text: 'text' (list_build, phrase_build, checklist, chat_bubbles) or a
    leading 'label' with no number beside it (timeline_steps); None where a
    row needs more than its words (bar_compare's value, spec_sheet's x/y)."""
    if "text" in fields:
        return "text"
    if fields and fields[0] == "label" and not {"value", "x", "y"} & set(fields):
        return "label"
    return None


def _visible_text(v):
    """A template string as it reads on screen: without the *accent* stars,
    each ' / ' line break one space."""
    return str(v).replace("*", "").replace(" / ", " ")


def _unset(p, v):
    """An empty string for a non-text parameter is "not given": a client
    that sends every optional field ("tier": "") meant the default (five
    word_slam refusals 'tier must be one of [...]' in one run)."""
    return p.get("type", "str") in ("enum", "color", "float", "int",
                                    "bool") \
        and isinstance(v, str) and not v.strip()


def _enum_key(x):
    return re.sub(r"[^a-z0-9]", "", str(x).lower())


def _nearest_enum(v, vals, default=None):
    """The allowed value an off-list one meant, so the write applies (#2623:
    'Inter' / 'Montserrat Black' for a font refused six times in one request
    and the request ended short). Same letters ignoring case and spacing,
    then a family prefix either way ('Inter' -> 'Inter Display', 'Montserrat
    ExtraBold' -> 'Montserrat'), then the closest spelling, then the
    template's default (or its first value). None only for an empty list."""
    vals = list(vals or [])
    if not vals:
        return None
    k = _enum_key(v)
    keyed = [(_enum_key(c), c) for c in vals]
    for kc, c in keyed:
        if kc == k:
            return c
    if len(k) >= 3:
        pref = [c for kc, c in keyed if kc and (k.startswith(kc) or kc.startswith(k))]
        if pref:
            return max(pref, key=lambda c: len(_enum_key(c)))
        close = difflib.get_close_matches(k, [kc for kc, _ in keyed], n=1, cutoff=0.75)
        if close:
            return dict(keyed)[close[0]]
    return default if default in vals else vals[0]


def _coerce(name, key, p, v, strict, notes=None):
    t = p.get("type", "str")
    where = f"{name}.{key}"
    if t in ("str", "text"):
        if not isinstance(v, (str, int, float)):
            raise ValueError(f"{where} must be text")
        v = str(v)
        if t == "str":
            v = " ".join(v.split())
        mx = int(p.get("max", 200))
        # The budget is what reads on screen: the *accent* stars and the
        # ' / ' line breaks are markup (a hook 'EX-TWITTER STAFF /
        # *"SHIFT TO THE RIGHT"*' is 36 characters of type, refused as 41;
        # 12 word_slam refusals in the JRE #2054 part 2 run alone).
        shown = len(_visible_text(v))
        if shown > mx:
            if strict:
                raise ValueError(
                    f"{where} is {shown} characters on screen; keep it to "
                    f"{mx} (the *stars* and ' / ' breaks are not counted)"
                    + (" — a lead-in line can go in 'kicker'"
                       if key == "text" and "kicker" in (
                           (_load().get(name) or {}).get("params") or {})
                       else ""))
            v = v[:mx]
        return v
    if t == "int":
        try:
            v = int(round(float(v)))
        except (TypeError, ValueError):
            raise ValueError(f"{where} must be a number")
        lo, hi = p.get("min"), p.get("max")
        if lo is not None:
            v = max(int(lo), v)
        if hi is not None:
            v = min(int(hi), v)
        return v
    if t == "float":
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{where} must be a number")
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError(f"{where} must be finite")
        lo, hi = p.get("min"), p.get("max")
        if lo is not None:
            v = max(float(lo), v)
        if hi is not None:
            v = min(float(hi), v)
        return round(v, 4)
    if t == "bool":
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)
    if t == "color":
        try:
            from schemas import coerce_hex
        except ImportError:   # the backend loads worker/schemas.py by path as worker_schemas
            from worker_schemas import coerce_hex
        got = coerce_hex(v)
        if got is None:
            raise ValueError(f"{where} '{v}' is not a colour; use #RRGGBB")
        return got
    if t == "enum":
        vals = p.get("values") or []
        if v not in vals:
            got = _nearest_enum(v, vals, p.get("default"))
            if got is None:
                raise ValueError(f"{where} must be one of {vals}")
            if notes is not None:
                notes.append(f"{where} '{v}' is not one of {vals}: drew '{got}'")
            print(f"[motion] {where}: '{str(v)[:40]}' -> '{got}'", flush=True)
            return got
        return v
    if t == "list":
        if isinstance(v, str):
            v = [x.strip() for x in v.split("|") if x.strip()]
        if not isinstance(v, list):
            raise ValueError(f"{where} must be a list of strings")
        mx_items, mx = int(p.get("max_items", 8)), int(p.get("max", 80))
        if strict and len(v) > mx_items:
            raise ValueError(f"{where} has {len(v)} items; maximum {mx_items}")
        out = []
        for x in v[:mx_items]:
            x = " ".join(str(x).split())
            if strict and len(x) > mx:
                raise ValueError(f"{where} item '{x[:20]}…' exceeds {mx} characters")
            out.append(x[:mx])
        return out
    if t == "rows":
        if not isinstance(v, list):
            raise ValueError(f"{where} must be a list of objects")
        fields = p.get("fields") or ["label"]
        mx_items, mx = int(p.get("max_items", 6)), int(p.get("max", 60))
        if strict and len(v) > mx_items:
            raise ValueError(f"{where} has {len(v)} rows; maximum {mx_items}")
        # A row given as plain text is that row's printed line (list_build
        # rows=['NO LEADER', ...]: refused "rows must be objects" 6 times in
        # the 24 h to 23 Oct, 4592 and 4595 in the Altman run).
        text_field = _row_text_field(fields)
        out = []
        for j, row in enumerate(v[:mx_items]):
            if isinstance(row, (str, int, float)) and not isinstance(row, bool) \
                    and text_field:
                row = {text_field: str(row)}
            if not isinstance(row, dict):
                raise ValueError(f"{where} rows must be objects with {fields}")
            if strict:
                # the row's printed text is never cut short in silence: a
                # 42-character list row was drawn as its first 32 (4583,
                # 'TO STILL MAKE MISTAKES AND LEARN' with 'FROM THEM' gone)
                for f in fields:
                    shown = len(_visible_text(" ".join(str(row.get(f, "")).split())))
                    if shown > mx:
                        raise ValueError(
                            f"{where}[{j}].{f} is {shown} characters on screen; "
                            f"keep it to {mx} (the *stars* are not counted) — "
                            "shorten it or split it across two rows")
            clean = {f: " ".join(str(row.get(f, "")).split())[:mx] for f in fields}
            if strict:
                _check_row(f"{where}[{j}]", row, clean, fields, p.get("field_types") or {})
            out.append(clean)
        return out
    if t == "json":
        # Wave 4 (4B): a solved structure a template draws (the ui_scene
        # graph) — data, never printed text (caption_carry reads only
        # str/text/list/rows)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                raise ValueError(f"{where} must be a JSON object")
        if not isinstance(v, (dict, list)):
            raise ValueError(f"{where} must be a JSON object")
        size = len(json.dumps(v, separators=(",", ":")))
        if size > int(p.get("max", 20000)):
            raise ValueError(f"{where} is {size} bytes; keep it to "
                             f"{int(p.get('max', 20000))}")
        return v
    if t == "asset":
        v = str(v).strip()
        if not v or len(v) > 500:
            raise ValueError(f"{where} must be a project asset key")
        return v
    raise ValueError(f"{where}: unsupported parameter type {t}")


def normalize_params(name, params, html=None, strict=False, notes=None):
    """Validated params for a template (lenient by default; see module doc)."""
    params = dict(params or {})
    if name == "html":
        if not (html or "").strip():
            raise ValueError("template 'html' needs an html composition")
        blob = json.dumps(params, ensure_ascii=False)
        if len(blob) > 20000:
            raise ValueError("params for an html composition exceed 20 KB")
        return json.loads(blob)
    s = spec(name)
    out = {}
    unknown = [k for k in params if k not in s["params"]]
    if unknown and strict:
        # A parameter this template does not have changes nothing it draws:
        # the graphic goes on and the caller reads what was left out.
        print(f"[motion] {name}: left out {unknown}", flush=True)
    for key, p in s["params"].items():
        if key in params and params[key] is not None \
                and not _unset(p, params[key]):
            out[key] = _coerce(name, key, p, params[key], strict, notes)
        elif p.get("required"):
            raise ValueError(f"{name} needs '{key}' ({p.get('hint') or p.get('type', 'str')})")
        elif "default" in p:
            out[key] = p["default"]
    return out


def check_params(name, params, html=None, notes=None):
    """Strict validation for write tools; raises ValueError with guidance.
    A value it resolves instead (an off-list enum) is said in ``notes``."""
    return normalize_params(name, params, html=html, strict=True, notes=notes)


def asset_params(name, params):
    """{param: storage_key} for asset-typed params of a template."""
    if name == "html":
        return {k: v for k, v in (params or {}).items()
                if k.startswith("asset_") and isinstance(v, str)}
    s = spec(name)
    return {k: params[k] for k, p in s["params"].items()
            if p.get("type") == "asset" and params.get(k)}


# Templates whose page params are SOLVED per canvas (Wave 2): name ->
# "module:function" taking (item, out_w, out_h, fps) and returning extra
# params (underscore keys). Resolved lazily; a failure leaves the page to
# draw its own fallback (never the render).
DERIVED = {"typeset": "typeset.layoutdoc:page_params",
           # the corner mark's zone for THIS canvas at render time, so a HUD
           # written against an earlier mark (v5: top-left) lays its corner
           # furniture around the mark the export actually carries
           "hud": "keepout:hud_mark_params"}


def derived_params(item, out_w, out_h, fps):
    spec_ = DERIVED.get(item.get("template"))
    if not spec_:
        return {}
    try:
        import importlib
        mod, fn = spec_.split(":")
        return dict(getattr(importlib.import_module(mod), fn)(
            item, out_w, out_h, fps) or {})
    except Exception as e:  # noqa: BLE001 — degrade the item, never the render
        print(f"[render] motion '{item.get('id')}' solve failed: "
              f"{str(e)[:160]}", flush=True)
        return {}


def build_job(item, out_w, out_h, fps, asset_locals=None, plate=None,
              yields=None):
    """motion_engine.RenderJob for one MotionItem dict. ``plate`` is the
    measured picture under it (motion_layer.measure_plates), or None;
    ``yields`` a persistent item's hand-over windows (motion_layer.
    yield_windows), or None."""
    name = item["template"]
    dw, dh = motion_engine.design_size(out_w, out_h)
    full = float(item.get("full_duration_s") or (float(item["end"]) - float(item["start"])))
    span = float(item["end"]) - float(item["start"])
    phase = float(item.get("phase_s") or 0.0)
    params = dict(item.get("params") or {})
    if item.get("reading"):
        # the engine's timing of a lockup to the speech (MotionItem.reading)
        params["_reading"] = item["reading"]
    if item.get("series"):
        # a parallel run's shared sizing (MotionItem.series)
        params["_series"] = item["series"]
    # Wave 2 seam (INTERFACES_W2.md §3.3): a template whose geometry is
    # solved in Python for THIS canvas (typeset: the LayoutDoc)
    params.update(derived_params(item, out_w, out_h, fps))
    assets = {}
    for key, storage_key in asset_params(name, params).items():
        local = (asset_locals or {}).get(storage_key)
        if local:
            ext = os.path.splitext(local)[1].lower() or ".bin"
            assets[f"{key}{ext}"] = local
            params[key] = f"{motion_engine.ORIGIN}/assets/{key}{ext}"
        else:
            params[key] = None
    body = item.get("html") if name == "html" else motion_engine.template_body(name)
    html = motion_engine.build_document(body, params=params, duration=full, fps=fps,
                                        design_w=dw, design_h=dh, plate=plate,
                                        yields=yields)
    if plate and len(html.encode("utf-8")) > motion_engine.MAX_HTML_BYTES \
            and any("d" in s for s in plate.get("s") or []):
        # the detail grids go first (the means still decide legibility)
        plate = dict(plate, s=[{k: v for k, v in s.items() if k != "d"}
                               for s in plate.get("s") or []])
        plate.pop("dq", None)
        html = motion_engine.build_document(body, params=params, duration=full, fps=fps,
                                            design_w=dw, design_h=dh, plate=plate,
                                            yields=yields)
    if plate and len(html.encode("utf-8")) > motion_engine.MAX_HTML_BYTES:
        # the plate fails open: it never pushes a composition over the cap
        # (an authored page near the limit renders as it did without one)
        html = motion_engine.build_document(body, params=params, duration=full, fps=fps,
                                            design_w=dw, design_h=dh, yields=yields)
    box = None
    if item.get("box"):
        x0, y0, x1, y1 = item["box"]
        box = [x0 * dw, y0 * dh, x1 * dw, y1 * dh]
    return motion_engine.RenderJob(html=html, out_w=out_w, out_h=out_h, fps=fps,
                                   duration=span, t0=phase, box=box, assets=assets,
                                   label=f"motion '{item.get('id')}' ({name})")
