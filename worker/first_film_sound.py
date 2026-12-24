"""Level first-film cues on the reference's transient and voice windows.

A maximum in one 20 ms FFT band is not a perceptual level: a tiny bright
click could pass that test while sitting 15 dB under the voice. The reference
uses a 50 ms cue peak against 400 ms of voice, not a 200 ms cue average.
"""
import math
import numpy as np

# Reference-led hierarchy, measured over the ear's transient integration
# window. A counter still sits below an accent; all retain their own timbre.
RELATIVE_DB = {'hero': 0.0, 'accent': -2.0, 'body': -3.0, 'tick': -6.0}
BACKGROUND_DB = {'hero': 10.0, 'accent': 8.0, 'body': 7.0, 'tick': 5.0}


# Programme samples fed to the leveller probe and gained per chunk: a whole
# 48-min programme as one bytes copy plus a float64 gain curve was 1.1 GB of
# the 3.1 GB that killed every first cut of p6466 on its 2 GiB slot (#2174).
CHUNK_FRAMES = 1 << 20


def renderer_source(signal, rate):
    """Predict the renderer's source leveller, before the cue mix.

    Its local gain can differ from a film-wide loudness shift by >10 dB.
    Measure stereo exactly as the renderer does, then use the same knots.
    The temporary metadata belongs to the worker's run-local TMPDIR.
    The programme streams to the probe and is gained chunk by chunk, so the
    only full-length array made here is the mono voice it returns.
    """
    import pathlib
    import subprocess
    import tempfile
    import time
    import dialogue_level
    x = np.asarray(signal, np.float32)
    if x.ndim == 1:
        x = x[:, None]
    # 20 s held a short film; a long programme needs time in proportion.
    timeout = 20.0 + len(x) / float(rate) / 20.0
    with tempfile.TemporaryDirectory(prefix='first-film-level-') as temp:
        path = pathlib.Path(temp) / 'levels.txt'
        proc = subprocess.Popen(['ffmpeg', '-v', 'error', '-f', 'f32le', '-ar', str(rate),
                                 '-ac', str(x.shape[1]), '-i', 'pipe:0', '-af',
                                 dialogue_level.probe_chain(str(path)), '-f', 'null', '-'],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        deadline = time.monotonic() + timeout
        try:
            for i in range(0, len(x), CHUNK_FRAMES):
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                proc.stdin.write(np.ascontiguousarray(x[i:i + CHUNK_FRAMES]).tobytes())
            proc.stdin.close()
            err = proc.stderr.read()
            code = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        if code:
            raise subprocess.CalledProcessError(code, proc.args, stderr=err)
        knots = dialogue_level.gain_knots(dialogue_level.parse_probe(path.read_text()))
    out = np.empty(len(x), np.float32)
    if knots:
        ts, gains = zip(*knots)
    for i in range(0, len(x), CHUNK_FRAMES):
        part = x[i:i + CHUNK_FRAMES].mean(axis=1)
        if knots:
            t = np.arange(i, i + len(part)) / float(rate)
            part *= (10 ** (np.interp(t, ts, gains) / 20)).astype(np.float32)
        out[i:i + len(part)] = part
    return out, list(knots) if knots else []


def peak_power(signal, rate, window_s=.2):
    x = np.asarray(signal, np.float32).reshape(-1)
    if not len(x):
        return 0.0
    # Phone-speaker range; a sub-only impact cannot satisfy this test.
    bins = np.fft.rfftfreq(len(x), 1 / rate)
    spectrum = np.fft.rfft(x)
    spectrum[(bins < 150) | (bins > 6500)] = 0
    x = np.fft.irfft(spectrum, len(x))
    n = max(1, int(window_s * rate))
    if len(x) < n:
        return float(np.sum(x*x) / n)
    sums = np.concatenate(([0.0], np.cumsum(x*x)))
    return float(np.max((sums[n:] - sums[:-n]) / n))


def background_power(signal, rate):
    """Typical 50 ms background energy, excluding sparse source transients."""
    x = np.asarray(signal, np.float32).reshape(-1)
    n = max(1, round(.05 * rate))
    count = len(x) // n
    if not count:
        return 0.0
    return float(np.median(np.mean(x[:count*n].reshape(count, n)**2, axis=1)))


def level(sounds, voice, fps, shift_db=0.0, *, speaks=True, bed=None):
    from score import sound
    out, evidence = [], []
    v = (np.asarray(voice, np.float32).reshape(-1) if voice is not None else np.zeros(0, np.float32)) * 10 ** (shift_db / 20)
    for item in sounds:
        it = dict(item)
        if it.get('s') not in sound.library() or it.get('layer') == 'lead':
            out.append(it)
            continue
        raw = sound.sample_pcm(it['s'])
        # A cue at frame zero cannot lead the picture. The former negative
        # start trim cut past its attack, leaving only the impact's tail.
        if int(it.get('event_f') or 0) == 0 and it.get('trim_s'):
            meta = sound.library()[it['s']]
            attack = float(meta.get('hit_s') or meta.get('peak_s') or 0)
            trim = max(0.0, attack - .025)
            if trim < float(it['trim_s']):
                if it.get('dur_s') is not None:
                    it['dur_s'] += float(it['trim_s']) - trim
                it['trim_s'] = round(trim, 4)
        raw = raw[int(round(float(it.get('trim_s') or 0) * sound.AR)):]
        if it.get('dur_s') is not None:
            raw = raw[:max(0, int(round(float(it['dur_s']) * sound.AR)))]
        hit = float(it.get('event_f') or 0) / fps
        # Use nearby dialogue, including when the cue lands in a breath.
        # Matching only the silence at the exact hit made gap cues disappear.
        a, b = max(0, int((hit - 1.5) * sound.AR)), min(len(v), int((hit + 1.5) * sound.AR))
        vp = peak_power(v[a:b], sound.AR, min(.4, max(1, b-a)/sound.AR))
        sp = peak_power(raw, sound.AR, .05)
        if sp <= 1e-12:
            out.append(it)
            continue
        # A quiet source gets the nominal dialogue reference, not a huge
        # boost from matching an unmeasurable silence or noise floor.
        voice_db = (-20.0 if vp <= 1e-8 else
                    max(-26.0, min(-12.0, 10 * math.log10(vp))))
        target = voice_db + RELATIVE_DB.get(it.get('tier'), -3.0)
        # A music-only upload is a background, not a dialogue reference.
        # Matching a body cue below that source makes it disappear. Likewise
        # account for a separately arranged bed on talking films. Keep the
        # hero/body/tick hierarchy; this is component gain, never a count.
        background = 0.0
        if not speaks:
            background += background_power(v[a:b], sound.AR)
        if bed is not None:
            background += background_power(np.asarray(bed)[a:max(a, int((hit+1.5)*sound.AR))], sound.AR)
        background_db = 10 * math.log10(background) if background > 1e-8 else None
        if background_db is not None:
            target = max(target, background_db + BACKGROUND_DB.get(it.get('tier'), 7.0))
        wanted = target - 10 * math.log10(sp)
        peak = float(np.abs(raw).max()) if len(raw) else 0
        # A blanket -6 dB sample-peak ceiling left short, high-crest real
        # recordings 7-13 dB under dialogue, regardless of the target. Keep
        # each recording below full scale; the ordinary float mix/master
        # owns the combined peak. Do not clip or synthesize the recording.
        headroom = -1 - 20 * math.log10(max(peak, 1e-9))
        gain = round(min(12.0, headroom, max(float(it.get('db', -30)), wanted)), 1)
        # Explicitly softer authored cues stay soft unless they are part of
        # the automatic hierarchy. All generated body/tick cues are levelled.
        if it.get('tier'):
            it['db'] = gain
        evidence.append({'id': it.get('id'), 'gain_db': it.get('db'),
                         'peak50_over_voice400_db': round(10 * math.log10(sp) + float(it['db']) - voice_db, 1),
                         'target_over_voice_db': RELATIVE_DB.get(it.get('tier'), -3.0),
                         'headroom_limited': wanted > headroom,
                         'background_db': background_db,
                         'peak50_over_background_db': (round(10 * math.log10(sp) + float(it['db']) - background_db, 1) if background_db is not None else None),
                         'method': '50ms phone-band cue peak / nearby 400ms voice; pre-master, not a final-mix audible count'})
        out.append(it)
    return out, evidence


def bed_space(song, sounds, fps, rate):
    """Ease a short 6 dB bed dip at each cue attack, not just hero impacts."""
    out = np.asarray(song, np.float32).copy()
    curve = np.ones(len(out), np.float32)
    for item in sounds:
        if item.get('layer') == 'lead':
            continue
        hit = float(item.get('event_f') or 0) / fps
        a, h, b = max(0, int((hit - .08)*rate)), max(0, int(hit*rate)), min(len(out), int((hit + .28)*rate))
        h = min(h, b)
        if b <= a:
            continue
        env = np.concatenate((np.linspace(1, .5, h-a, endpoint=False),
                              .5 + .5 * (1-np.cos(np.linspace(0, np.pi, b-h))) / 2))
        curve[a:b] = np.minimum(curve[a:b], env)
    out *= curve[:, None] if out.ndim == 2 else curve
    return out


def chain(ctx):
    """Give the old first-cut path the same sound designer on its real events.

    Translate timeline facts, not transcript keywords. Captions are excluded.
    Checked library recordings are resolved through the ordinary write gate.
    """
    import copy
    import agent_tools
    import music_gate
    import schemas
    import timeline
    from score import sound
    edl = copy.deepcopy(ctx.latest_edl()['json'])
    if edl.get('sfx') or getattr(ctx, 'director_version', None):
        return None
    if getattr(ctx, 'first_cut_register', None) == 'solemn':
        # The planner read the footage as solemn (a funeral, a prayer, an
        # appeal): no riser, impact or whoosh is laid over it (p6917, #3563).
        report = {'register': 'solemn', 'placed_on_chain': 0}
        phases = dict(getattr(ctx, 'first_cut_phases', None) or {})
        phases['chain_sound'] = report
        ctx.first_cut_phases = phases
        return report
    fps = 30.0
    duration = float(schemas.program_duration(edl))
    if duration <= .1:
        return None
    items, spine = [], []
    for i, block in enumerate(timeline.program_blocks(edl)):
        frames = [round(block['out_start']*fps), round(block['out_end']*fps)]
        if block['kind'] == 'insert':
            items.append({'id': f'insert{i}', 'k': 'shot', 'f': frames, 'pic': f'insert:{i}'})
        else:
            src = [block['src_start'], block['src_end']]
            items.append({'id': f'take{i}', 'k': 'shot', 'f': frames, 'pic': 'main', 'src': src})
            spine.append({'f': frames, 'src': src})
    # Legacy cutaways live in fx, not in timeline inserts. Expose their
    # actual entry AND return cuts to the sound designer while retaining
    # the original voice spine underneath them.
    cutaways = [fx for fx in edl.get('fx') or [] if fx.get('type') == 'broll'
                and (fx.get('source') or {}).get('asset_key')]
    if cutaways:
        base, items = items, []
        bounds = {f for shot in base for f in shot['f']}
        for fx in cutaways:
            bounds.update([max(0, min(round(duration*fps), round(float(fx.get(k) or 0)*fps)))
                           for k in ('start', 'end')])
        bounds = sorted(bounds)
        for n, (a, b) in enumerate(zip(bounds, bounds[1:])):
            if b <= a:
                continue
            active = next((fx for fx in reversed(cutaways)
                           if float(fx.get('start') or 0)*fps <= (a+b)/2
                           < float(fx.get('end') or 0)*fps), None)
            if active:
                items.append({'id': f'broll{n}', 'k': 'shot', 'f': [a,b],
                              'pic': 'asset:' + active['source']['asset_key']})
                continue
            shot = next((shot for shot in base if shot['f'][0] <= a < shot['f'][1]), None)
            if shot:
                part = dict(shot, id=f"{shot['id']}.{n}", f=[a,b])
                if shot.get('src'):
                    start, end = shot['src']
                    scale = (end-start)/max(1, shot['f'][1]-shot['f'][0])
                    part['src'] = [start+(a-shot['f'][0])*scale,
                                   start+(b-shot['f'][0])*scale]
                items.append(part)
    for i, item in enumerate(edl.get('motion') or []):
        # Motion-caption templates are stored in captions, not this display list.
        a, b = float(item.get('start') or 0), float(item.get('end') or 0)
        if b > a:
            items.append({'id': f'display{i}', 'k': 'word', 'role': 'big',
                          'on': round(a*fps), 'f': [round(a*fps), round(b*fps)]})
    for i, item in enumerate(edl.get('overlays') or []):
        a = float(item.get('start') or 0)
        b = a + float(item.get('duration_s') or 0)
        if b > a:
            items.append({'id': f'overlay{i}', 'k': 'card', 'pic': f'overlay:{i}',
                          'w': 1, 'h': 1, 'f': [round(a*fps), round(b*fps)]})
    src = ctx.proxy_path()
    l1 = {'fps': fps, 'dur_f': round(duration*fps), 'spine': spine,
          'items': items, 'assets': {'main': {'abs': src}}, 'sound': []}
    index = dict(ctx.index or {}, first_film={'frame': '9:16'})
    perception = None
    if index.get('director_preparation'):
        from score import preparation
        restored = preparation.restore(index, src, ctx.workdir)
        if restored:
            index, perception = restored
    # The coarse scene index misses cuts within montages. Reuse only the
    # source-validated pixel measurements already made during indexing.
    # No arranged track does not imply no music: the upload may carry a bed.
    video = index.get('video') or {}
    sounds, report = sound.design(l1, src=src, index=index, perc=perception,
                                  bed=True if edl.get('music') else None,
                                  level_source=schemas.master_loudness(
                                      edl, video.get('width'), video.get('height')) == 'social')
    placed = []
    for item in sounds:
        if item.get('s') not in sound.library():
            continue
        asset, error = agent_tools._resolve_sfx(ctx, 'sound:' + item['s'])
        if error or not asset:
            continue
        key = asset['storage_key']
        music_gate.grant_sfx(ctx, key)
        cue = {'id': item['id'], 'storage_key': key, 'at': round(item['start_s'], 3),
               'gain_db': item['db'], 'purpose': f"first-film {item.get('for') or 'picture event'}"}
        if item.get('trim_s'):
            cue['offset_s'] = item['trim_s']
        if item.get('dur_s'):
            cue['dur_s'] = item['dur_s']
        placed.append(cue)
    if placed:
        edl['sfx'] = placed
        result = ctx.apply_score(edl, 'sound design on the first film’s picture and graphic events')
        report['write'] = str(result)[:120]
    report['placed_on_chain'] = len(placed)
    phases = dict(getattr(ctx, 'first_cut_phases', None) or {})
    phases['chain_sound'] = report
    ctx.first_cut_phases = phases
    return report
