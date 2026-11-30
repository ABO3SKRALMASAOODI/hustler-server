"""Bring a retained encoded observation upstream to the next documentary assembly."""
from pathlib import Path
from urllib.parse import urldefrag


def publication(clip):
    return urldefrag((clip.get('source') or {}).get('url') or '').url


def repeated_passage(left, right):
    """Two saved crops can show the same printed paragraph with different underlines."""
    if not (left.get('document') and right.get('document') and publication(left) == publication(right)):
        return False
    if left.get('shows') and left['shows'] == right.get('shows'):
        return True
    import numpy as np
    from PIL import Image
    samples = []
    for clip in (left, right):
        try:
            with Image.open(clip['path']) as image:
                samples.append(np.asarray(image.convert('L').resize((96, 48)), dtype=float))
        except OSError:
            return False
    a, b = samples
    return np.mean(np.abs(a-b)) < 5 and a.std() > 1 and b.std() > 1 and np.corrcoef(a.flat, b.flat)[0, 1] > .9


def present_primary_evidence(ctx, script, rows, clock, footage):
    """Carry the authored publication into a repaired slot and advance repeated readings."""
    from interval_evidence import panel_shots
    bank = list(footage.get('editorial', {}).get('bank', []))
    for line in footage.get('lines', []):
        bank.extend(line['clips'])
    catalogue = {c['catalogue_id']: c for c in bank if c.get('catalogue_id')}
    gaps, notes, originals = [], {}, {}
    previous = None
    for row in rows:
        clip = row['clip']
        a, b = row['f']
        repeated = (previous is not None and previous['f'][1] == a
                    and repeated_passage(previous['clip'], clip))
        previous = row
        if row.get('real_voice'):
            continue
        seg = script['script']['segments'][row['seg']]
        words = clock.seg_words(row['seg'])
        beat = next((v for v in reversed(seg.get('visual_beats', []))
                     if v['word_start'] == 0 or (v['word_start'] < len(words)
                     and clock.f(words[v['word_start']]['t0']) <= (a+b)/2)), {})
        intended = [catalogue.get(key, {}) for key in beat.get('archive_ids', [])]
        urls = {publication(c) for c in intended}
        direct = (len(urls) == 1 and all(c.get('primary_passage') for c in intended)
                  and publication(clip) not in urls)
        if not (direct or repeated):
            continue
        original = intended[0] if direct else clip
        originals[a] = original
        reason = ('Show the original publication selected for these words.' if direct
                  else 'Advance the explanation beyond the same printed paragraph shown in the preceding shot.')
        notes[str(a)] = [reason + ' Use this publication: ' + publication(original)]
        gaps.append(dict(seg=row['seg'], start=a/30, end=b/30, seconds=(b-a)/30,
                         words=row.get('context', row['say']), heard=row['say']))
    if not gaps:
        return rows
    panels = {r['f'][0]: r for r in panel_shots(ctx, script, gaps, clock, notes)}
    result = []
    for row in rows:
        a, b = row['f']
        original = originals.get(a)
        if original:
            panel = panels.get(a)
            if panel and publication(panel['clip']) == publication(original):
                row = panel
            elif publication(row['clip']) != publication(original):
                row = dict(row, clip=original, src=[0, (b-a)/30])
        result.append(row)
    return result


def corrections(ctx, script, rows, clock, report):
    from interval_evidence import panel_shots
    gaps = []
    feedback = {}
    for i in report.get('rejected', []):
        row = rows[i]
        if row.get('real_voice'):
            continue
        a, b = row['f']
        gaps.append(dict(seg=row['seg'], start=a/30, end=b/30, seconds=(b-a)/30,
                         words=row.get('context', row['say']), heard=row['say']))
        verdict = report['evidence'].get(str(i), report['evidence'].get(i))
        feedback[str(a)] = [verdict['reason']]
    return panel_shots(ctx, script, gaps, clock, feedback) if gaps else []


def reuse(ctx, script, rows, clock):
    import cinema as C
    from interval_evidence import signature
    root = Path(ctx.supply)
    receipt = root/'picture-input.json'
    previous = root/'shots.json'
    review = root/'picture_check.json'
    # Rebuilding the plan can precede final voice measurement. Read the actual
    # picture evidence here, without waiting for all the other finish checks.
    def identity(row):
        c = row['clip']
        return signature([row['f'], row['src'], c['source']['url'], c.get('content_hash'),
                          c.get('graphic_id'), c['time_range'], row['say'], row.get('context')])
    record = root/'programme-corrections.json'
    saved = C.read(record) if record.exists() else {}
    if receipt.exists() and review.exists() and previous.exists():
        stamp = C.read(receipt)
        if stamp['shots'] == C.digest(previous):
            old = C.read(previous)
            from rendered_cache import adopt
            adopt(ctx,old,C.read(root/'pack.json')['pack']['words'])
            report = C.read(review)
            # Preserve receipts, including every reason for a failed pairing.
            C.save(root/'programme-history'/stamp['film']/'review.json', report)
            current = {identity(r) for r in rows}
            pending = [i for i in report['rejected'] if identity(old[i]) in current
                       and identity(old[i]) not in saved]
            if pending:
                replacements = corrections(ctx, script, old, clock, dict(report, rejected=pending))
                original = {tuple(r['f']): r for r in old}
                for replacement in replacements:
                    saved[identity(original[tuple(replacement['f'])])] = replacement
                C.save(record, saved)
    return [saved.get(identity(row), row) for row in rows]


def assemble(ctx, script, rows, clock):
    """Try a cited replacement for source mismatches on the real word clock."""
    import cinema as C
    rows = reuse(ctx, script, rows, clock)
    review = C.source_review(ctx, rows, required=False)
    if review['ok']:
        return rows
    replacements = {tuple(row['f']):row for row in corrections(ctx,script,rows,clock,review)}
    fixed = [replacements.get(tuple(row['f']),row) for row in rows]
    C.source_review(ctx,fixed)
    return fixed
