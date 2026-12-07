"""What code this process is actually running (round 56).

THE PROBLEM THIS EXISTS FOR. The render/index work lives on a SECOND service —
historically a hand-deployed Cloud Run executor, now the primary Modal app with
Cloud Run retained as fallback — while the dispatcher on Render deploys
independently. So a partial rollout can update one half of the system and
silently leave the other half on different source.
Nothing anywhere reported the difference. It has now cost real users twice:

  * Round 53 — every finished export was hidden behind a `trans_v` stamp the
    executor never wrote, because the executor predated the code that writes it.
    41 of 41 finals undownloadable, one customer pressing Download 17 times.
  * Round 55 — an executor 19 hours older than the round-52 render fix stretched
    a customer's export to 158.58s for a 150.48s edit and failed verification
    three times, while REJECTING his previews outright because his EDL used a
    `stylize` kind the older schema had never heard of. Both round-52 changes
    were committed, pushed, tested and live on the dispatcher. Neither was
    running where the pixels are made.

Both diagnoses took a day of database forensics to reach a fact that a single
HTTP GET should have stated. So this module makes the answer cheap.

WHY A CONTENT FINGERPRINT AND NOT A VERSION CONSTANT. There are already four
paired constants in this codebase (`PIPELINE_VERSION`, `OUTRO_VERSION`,
`TRANSITION_VERSION`, `TIMELINE_MEDIA_VERSION`) and every one of them catches
skew only when someone remembers to bump it. Neither incident above involved a
bumped constant — round 52 changed the render CLOCK and the stylize ENUM, which
are not the kind of change anyone thinks to stamp. A hash over the source needs
no discipline at all: if the two services are running different bytes, they
report different fingerprints, whatever changed.

Scope is the worker package's TOP-LEVEL runtime `*.py` — the shared program
itself. Not tests, tools, assets, or provider deployment adapters: those can
legitimately differ between Cloud Run and Modal, and a fingerprint that cries
skew when the shared renderer is identical is worse than no fingerprint. Each
provider reports its adapter separately.

The fingerprint is NEVER a gate. It does not refuse a job, hold back a render
or withhold a result — that is precisely the round-53 mistake, where a version
check that could only say "no" hid finished work from every user on the
platform. It only ever explains.
"""

import hashlib
import os

_DIR = os.path.dirname(os.path.abspath(__file__))
_PROVIDER_ADAPTERS = frozenset({"modal_app.py", "setup_modal_executor.py"})
# Runtime packages of the shared program (Wave 0 registration seams,
# worker/devices/INTERFACES.md). Their modules ARE the renderer's schema and
# job registry, so a lane missing one is exactly the round-55 skew; and the
# Cloudflare deploy keys its source-layer rebuild on this fingerprint, so a
# file outside it could ship stale. Device cards are data the resolver obeys.
_RUNTIME_PACKAGES = ("fx_schemas", "tools_ext", "jobs_ext", "devices",
                     # Wave 4: the vendored depth network (batch lane) and
                     # the format packs / trend grammars agents read
                     "depth_anything", "formats",
                     # The Director (9 Nov): worker/score/ only, so its fixes
                     # moved nothing and 595643e6 reached 0 of 31 slots.
                     "score",
                     # The engine (12 Nov): worker/scene/ draws the frames a
                     # Score asks for. A fix there alone must roll the box.
                     # Its alien bank (13 Nov, worker/scene/alien/) is walked
                     # with it: tests/test_scene_alien.py holds that.
                     "scene",
                     # Footage (13 Nov): worker/footage/, reached from
                     # score/supply and stock.download through footage.seam.
                     "footage")
_RUNTIME_DATA = (".py", ".yaml", ".yml", ".json")
# Wave 0 runtime data the shared program obeys, outside any package: the
# device cost model the resolver spends against, the model pins whose
# versions are the sidecar version handshake (and that the image bakes), and
# the page libraries joined into every motion document. A change to any of
# them alone is a change in what renders, so it moves the fingerprint — and
# the Cloudflare source layer and the deploy verification with it. Every
# image carries these files (Dockerfile ``COPY . .``, Modal add_local_dir).
# requirements.txt (7 Dec 2026, P0 #2649): the pinned libraries ARE the
# program too. A yt-dlp bump alone left this fingerprint unmoved, so the box
# kept its old images and a customer's YouTube link kept failing after the fix
# was on main. Every image COPYs it (and requirements.d/), so slot and
# dispatcher hash the same bytes.
_RUNTIME_FILES = ("cost_model.json", "models.lock", "requirements.txt")
_RUNTIME_DIRS = (("models", (".json",)), ("requirements.d", (".txt",)),
                 (os.path.join("motion", "lib"), (".js",)),
                 # The skills are what the editor reads. The box rolls only
                 # when this fingerprint moves, so a skill-only fix passed CI
                 # and reached nobody (ticket #77).
                 ("skills", (".md",)),
                 # The Director's prompt and style boards are what it reads.
                 (os.path.join("score", "prompts"), (".md",)),
                 (os.path.join("score", "assets", "styles"), (".jpg",)),
                 # The engine's shaders are its program as much as its Python.
                 (os.path.join("scene", "glsl"), (".glsl",)),
                 # The music library and the references' music profiles the
                 # chooser reads (music_choose.py, 13 Nov 2026).
                 ("music_library", (".json",)))

_cached = None


def _source_files():
    """The top-level modules, then the runtime packages' files, sorted — a
    stable list on any filesystem."""
    try:
        names = sorted(n for n in os.listdir(_DIR)
                       if n.endswith(".py") and not n.startswith(".")
                       and n not in _PROVIDER_ADAPTERS)
    except OSError:
        return []
    out = [os.path.join(_DIR, n) for n in names]
    for pkg in _RUNTIME_PACKAGES:
        found = []
        for root, dirs, files in os.walk(os.path.join(_DIR, pkg)):
            dirs[:] = sorted(d for d in dirs
                             if not d.startswith((".", "__pycache__")))
            found.extend(os.path.join(root, f) for f in files
                         if f.endswith(_RUNTIME_DATA)
                         and not f.startswith("."))
        out.extend(sorted(found))
    out.extend(p for p in (os.path.join(_DIR, n) for n in _RUNTIME_FILES)
               if os.path.isfile(p))
    for sub, exts in _RUNTIME_DIRS:
        try:
            names = sorted(n for n in os.listdir(os.path.join(_DIR, sub))
                           if n.endswith(exts) and not n.startswith("."))
        except OSError:
            continue
        out.extend(os.path.join(_DIR, sub, n) for n in names)
    return out


def code_version():
    """A short fingerprint of this process's worker source.

    Same bytes -> same string, on any host. Computed once and cached: the files
    cannot change under a running process, and both callers (a boot line and a
    health response) are hot enough that re-reading forty files would be waste.

    Returns "unknown" if the source cannot be read. A diagnostic must never be
    the thing that fails, and "unknown" compares equal to nothing, so a skew
    warning it cannot substantiate is simply not printed.
    """
    global _cached
    if _cached is not None:
        return _cached
    h = hashlib.sha256()
    try:
        for path in _source_files():
            # The NAME is hashed as well as the bytes, so adding or deleting a
            # module moves the fingerprint even if the surviving files are
            # untouched — a deleted module is a code change like any other.
            h.update(os.path.relpath(path, _DIR).replace(os.sep, "/")
                     .encode("utf-8"))
            h.update(b"\0")
            with open(path, "rb") as f:
                h.update(f.read())
            h.update(b"\0")
    except OSError:
        _cached = "unknown"
        return _cached
    _cached = h.hexdigest()[:12]
    return _cached


def version_report():
    """Everything a human needs to tell two deploys apart, as plain JSON.

    The paired constants ride along beside the fingerprint. They are the coarse
    signal — when one of them differs the mismatch has a KNOWN consequence
    (stale index artifacts, an old end card, a stale transition cache, withheld
    timeline artwork) and the fix is documented next to each. The fingerprint is
    the fine one: it differs for any change at all, including the two that
    actually broke production.
    """
    import config
    import filmstrip
    import schemas
    feats = list(FEATURES)
    # Stems is per-BUILD, not per-code: the demucs dependency is baked into
    # the executor image and absent on slim builds, so the honest answer is
    # whether THIS process could actually run one (round 97).
    try:
        import stems
        if stems.available():
            feats.append("stems")
    except Exception:
        pass
    # Every registered EDL.fx type is a renderable capability (INTERFACES.md
    # §4): a write tool gates a new type on executor_supports("fx:<type>").
    feats.extend(f"fx:{t}" for t in schemas.FX_TYPES)
    return {
        "code_version": code_version(),
        "role": config.WORKER_ROLE,
        "pipeline_version": schemas.PIPELINE_VERSION,
        "outro_version": config.OUTRO_VERSION,
        "transition_version": config.TRANSITION_VERSION,
        "timeline_media_version": filmstrip.TIMELINE_MEDIA_VERSION,
        "features": feats,
        "processing_limits": {
            "cloudflare_index_input_bytes": config.CLOUDFLARE_MAX_INDEX_INPUT_BYTES,
            "cloudflare_preview_lease_s": config.cloudflare_timeout_for("preview"),
            "cloudflare_final_lease_s": config.cloudflare_timeout_for("final"),
        },
    }


# Capabilities this build can RENDER, advertised through /health so the
# dispatcher can gate a WRITE that the executor could not draw (round 96).
# The fingerprint above answers "same bytes?"; this answers "can it do X?" —
# which is the question a feature gate actually has, because the dispatcher
# auto-deploys on every push and the executor does not: exact-version
# equality would switch features off after every unrelated worker deploy.
# Append-only: removing a name re-enables the round-53 failure shape.
FEATURES = ("custom_filter",
            # worker/skew_guard.py: under source skew this executor checks
            # each job against its own release before any work, so the
            # Cloudflare Worker may serve it while a rollout converges.
            "skew_guard")
