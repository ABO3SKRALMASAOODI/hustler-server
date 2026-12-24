"""Never replace a before-style first cut with a demonstrably thinner film.

Both contenders are built by the product on this job, then measured from
rendered pixels and audio against the upload by the fixed edit_delta engine.
No subjective rating is assigned, and unavailable evidence never wins.
"""
import copy
import json
import os
import signal
import subprocess
import sys
import uuid

CLASSES = {'same_upload': 0, 'trim_only': 1, 'light_touch': 2, 'edited': 3}


# A film whose picture is this share or more from outside the upload (B-roll, cards, stills) holds pictures the
# upload does not; one under REUSED_ONLY is the upload's own frames re-cut.
OUTSIDE_PCT, REUSED_ONLY = 2.0, 0.5


def prefer_floor(candidate, floor):
    return prefer_floor_why(candidate, floor)[0]


def prefer_floor_why(candidate, floor):
    """(does the before-style floor win, why), measured. 15 Dec (p6842 #2116): a Director film that re-cut the
    upload's own frames 25 times (0% of its picture from outside) beat a chain film with B-roll and cards (3.3%
    from outside, 17% overlay) because each re-crop counted as a new picture, and the record never said why."""
    def outside(m):
        return float(m.get('unmatched_pct') or 0)
    def sounds(m):
        return len((m.get('taste') or {}).get('sound_times') or [])
    if (floor.get('class') not in {'same_upload', 'trim_only'} and outside(floor) >= OUTSIDE_PCT
            and outside(candidate) < REUSED_ONLY and float(candidate.get('shots_added') or 0) == 0
            and sounds(floor) + 1 >= sounds(candidate)):
        return True, (f"the before-style film shows pictures from outside the upload ({outside(floor):.1f}% of its "
                      f"picture) and the Director film only re-cuts the upload's own frames "
                      f"({outside(candidate):.1f}%)")
    won = _prefer_floor_rates(candidate, floor)
    return won, ("the before-style film is ahead on the measured departments" if won else
                 "the Director film is not thinner than the before-style film on any measured department")


def _prefer_floor_rates(candidate, floor):
    """A department floor: an extra crop or silent SFX item earns nothing."""
    if floor.get('class') in {'same_upload', 'trim_only'}:
        return False  # A raw/trim-only comparison is never a publishable first film.
    if candidate.get('class') not in CLASSES or floor.get('class') not in CLASSES:
        return False
    if floor.get('taste', {}).get('off_edit_steps', 0) > candidate.get('taste', {}).get('off_edit_steps', 0):
        return False
    def vector(m):
        dur = max(float(m.get('program_s') or 1), 1)
        sounds = len((m.get('taste') or {}).get('sound_times') or [])
        return (CLASSES[m['class']], float(m.get('shots_added') or 0) * 10 / dur,
                sounds * 10 / dur, float(m.get('camera_moves_added') or 0) * 10 / dur)
    c, f = vector(candidate), vector(floor)
    # The before-style cut is the floor, not a weighted score to beat by
    # trading away a department. Extra motion cannot buy inaudible sound,
    # and a classifier's "edited" label alone cannot waive missing pictures.
    if f[1] + .05 < c[1]:
        return False
    if f[2] + .05 < c[2]:
        return False
    def pictures(m):
        raw = (m.get('taste') or {}).get('raw') or {}
        if 'kinds' not in raw:
            return None
        duration = max(float(m.get('program_s') or 1), 1)
        at = sorted(float(row[0]) for row in raw['kinds']
                    if row[1] in ('new', 'jump') and 0 < float(row[0]) < duration)
        new = sum(row[1] == 'new' and 0 < float(row[0]) < duration for row in raw['kinds'])
        return len(at) * 10 / duration, max(b-a for a, b in zip([0.] + at, at + [duration])), len(at), new
    cp, fp = pictures(candidate), pictures(floor)
    # p5755: a 137-second take won over a 15-second cut because its
    # camera was counted more often. Source reorders are real cuts even
    # when shots_added is zero; a slower sequence is not a better floor.
    if cp is not None and (fp is None or fp[0] + .05 < cp[0] or fp[1] > cp[1] + .1 or fp[2] < cp[2]):
        return False
    # One jump inside the remaining take cannot replace a distinct subject
    # picture. In p5571 the floor removed the fountain entirely, leaving
    # only the person, yet its shorter duration made one detected jump win.
    if cp is not None and fp[3] < cp[3]:
        return False
    # A shorter denominator must not manufacture a better floor. p5571
    # lost a real picture change (2 -> 1), while its cut rate increased
    # because the baseline discarded over half the programme. Preserve
    # absolute added pictures and audible events as well as their rates.
    if float(floor.get('shots_added') or 0) < float(candidate.get('shots_added') or 0):
        return False
    if len((floor.get('taste') or {}).get('sound_times') or []) < len((candidate.get('taste') or {}).get('sound_times') or []):
        return False
    # Equal events in a shorter programme improve every rate and hold by
    # arithmetic alone. p5571's two contenders each had one detected jump;
    # the floor discarded the fountain and won solely by being 3s, not 8s.
    # Require an actual department improvement before shortening can win.
    if float(floor.get('program_s') or 0) < float(candidate.get('program_s') or 0) - .1:
        def absolute(m, pics):
            return (CLASSES[m['class']], float(m.get('shots_added') or 0),
                    len((m.get('taste') or {}).get('sound_times') or []),
                    float(m.get('camera_moves_added') or 0),
                    pics[2] if pics is not None else 0,
                    pics[3] if pics is not None else 0)
        if not any(a > b for a, b in zip(absolute(floor, fp), absolute(candidate, cp))):
            return False
    return (any(a > b + .05 for a, b in zip(f, c)) or
            (cp is not None and fp is not None and
             (fp[0] > cp[0] + .05 or fp[1] < cp[1] - .1)))


def needs_floor(measured):
    return measured.get('class') in CLASSES and (
        measured.get('class') != 'edited' or not measured.get('shots_added'))


def measure(ctx, worker_db, label):
    import db
    import storage
    import schemas
    preview = getattr(ctx, 'last_preview', None) or {}
    row = ctx.latest_edl() or {}
    if preview.get('edl_version') != row.get('version'):
        raise ValueError('comparison requires the current complete preview')
    asset = worker_db.run(db.get_asset, preview.get('render_asset_id')) or {}
    if not asset.get('storage_key'):
        raise ValueError('comparison preview has no file')
    path = os.path.join(ctx.workdir, 'floor_' + label + '.mp4')
    report = os.path.join(ctx.workdir, 'floor_' + label + '.json')
    source = ctx.proxy_path()
    storage.download_to(asset['storage_key'], path)
    prog = float(schemas.program_duration(row['json']))
    cmd = [sys.executable, '-m', 'film_measure', path, source, str(prog), report]
    process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    try:
        # The fixed meter matches up to three frames per programme second.
        # A 119s before-style film took 117s on the same retained preview;
        # the old 45s deadline discarded it after a successful render.
        # Give longer programmes a bounded measurement budget without
        # changing sampling, thresholds or the contender decision.
        process.wait(timeout=min(300., max(45., 30. + 2. * prog)))
        if process.returncode:
            raise RuntimeError('rendered comparison failed')
        with open(report) as handle:
            return json.load(handle)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        for file in (path, report):
            if os.path.exists(file):
                os.remove(file)


def _post_held(ctx):
    """Post the comparison cut's progress lines, now that it is the film
    the customer gets (#2887)."""
    held = getattr(ctx, 'first_cut_held_says', None) or []
    ctx.first_cut_held_says = None
    if not held:
        return
    import first_cut
    for step, label in held:
        first_cut._say(ctx, step, label)


def _carry_preview(ctx, worker_db, preview):
    """Put the winning film's finished preview under the restored version.

    #3547: restoring the film writes the same edit as a new version, and that
    version was then rendered a second time before the reply (117 of 121 first
    cuts in 28 days, 7 to 53 s each, 441 s once). Its file already exists.
    True when it now serves the restored version; False means render it."""
    import db
    import storage
    row = ctx.latest_edl() or {}
    asset_id = (preview or {}).get('render_asset_id')
    if not asset_id or preview.get('quality') == 'draft':
        return False
    key = None
    try:
        asset = worker_db.run(db.get_asset, asset_id) or {}
        old = asset.get('storage_key')
        if not old:
            return False
        key = f"{old.rsplit('/', 1)[0]}/{uuid.uuid4().hex}{os.path.splitext(old)[1]}"
        storage.copy_object(old, key)
        new = worker_db.run(db.carry_preview, ctx.project_id, asset_id,
                            row['version'], key)
    except Exception as exc:  # noqa: BLE001 - the ordinary render follows
        print(f"[first_cut] preview not carried over: {type(exc).__name__}: "
              f"{str(exc)[:160]}", flush=True)
        return False
    if not new:
        # The restore repaired a cut edge: a different film, rendered as usual.
        try:
            storage.delete_keys([key])
        except Exception:  # noqa: BLE001
            pass
        return False
    ctx.last_preview = {**preview, 'render_asset_id': new['id'],
                        'edl_version': row['version']}
    return True


def choose(ctx, worker_db, started, start_edl, steps, applied, picked, render, build):
    """Compare a missing-footage Director film with today's chain before delivery.

    The chain is itself the before-style floor on jobs that miss the Director.
    It must not be stripped by a later missing-footage fallback. Rich films
    keep their checked pictures when the measured candidate is already edited.
    """
    if not picked or picked.get('how') != 'director' or not start_edl:
        return steps, applied, picked, render
    row = ctx.latest_edl() or {}
    edl = row.get('json') or {}
    rec = {}
    old = copy.deepcopy(edl)
    public_preview = copy.deepcopy(getattr(ctx, 'last_preview', None))
    saved = (steps, applied, picked, render)
    changed = False
    more, floor_applied, floor_picked, floor_render = [], applied, picked, render
    try:
        candidate = measure(ctx, worker_db, 'candidate')
        rec['candidate'] = candidate
        if not needs_floor(candidate):
            rec['decision'] = 'candidate'
            rec['why'] = 'the Director film adds pictures of its own: no comparison needed'
            return saved
        # Allow the chain its ordinary generation budget. Never silently
        # skip it because the Director consumed the old chain's time limit.
        ctx.first_film_comparison = True
        result = ctx.apply_score(start_edl['json'], 'build the before-style first-cut comparison')
        if not str(result).startswith('EDL v'):
            raise RuntimeError('cannot build baseline from upload')
        changed = True
        ctx.director_version = None
        ctx.first_film_comparison = True
        try:
            more, floor_applied, floor_picked, floor_render = build()
        finally:
            ctx.first_film_comparison = False
        baseline = measure(ctx, worker_db, 'before_style')
        rec['before_style'] = baseline
        floor_wins, rec['why'] = prefer_floor_why(candidate, baseline)
        if floor_wins:
            import db
            preview = getattr(ctx, 'last_preview', None) or {}
            if not worker_db.run(db.publish_first_film_comparison, ctx.project_id,
                                 preview.get('render_asset_id'),
                                 (ctx.latest_edl() or {}).get('version')):
                raise RuntimeError('comparison was not eligible for publication')
            rec['decision'] = 'before_style'
            _post_held(ctx)
            ctx.director_version = None
            # No delayed footage upgrade may overwrite the winning floor.
            for name in ('director_upgrade', 'director_state'):
                state = getattr(ctx, name, None)
                if state and state.get('work'):
                    from score.film import discard_work
                    discard_work(state['work'], state.get('footage'))
                setattr(ctx, name, None)
            return steps + more, floor_applied, floor_picked, floor_render
        rec['decision'] = 'candidate'
    except Exception as exc:
        rec['unavailable'] = f'{type(exc).__name__}: {str(exc)[:120]}'
    finally:
        ctx.first_film_comparison = False
        # the comparison's lines that were not posted describe a cut the
        # customer does not get: they are dropped (#2887)
        ctx.first_cut_held_says = None
        phases = dict(getattr(ctx, 'first_cut_phases', None) or {})
        phases['never_below'] = rec
        ctx.first_cut_phases = phases
    if changed:
        result = ctx.apply_score(old, 'keep the better measured first film')
        if str(result).startswith('EDL v'):
            ctx.director_version = (ctx.latest_edl() or {}).get('version')
            if _carry_preview(ctx, worker_db, public_preview):
                rec['preview'] = 'carried'
            else:
                import first_cut
                render = first_cut._render_cut(ctx, steps, picked)
        else:
            rec['restore_error'] = 'candidate write refused; existing public preview retained'
            ctx.last_preview = public_preview
            return saved
    return steps, applied, picked, render
