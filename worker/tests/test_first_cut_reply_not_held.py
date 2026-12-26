"""#3547: the winning first film was rendered twice, and its reply waited.
#3535: the music's model pick lost its seconds to the ranking before it."""
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import first_cut  # noqa: E402
import first_cut_floor as floor  # noqa: E402
import storage  # noqa: E402


FILM = {'keep': [[1, 10]]}


def _run(monkeypatch, carried, copy=None, quality='approval'):
    row = {'version': 2, 'json': FILM}
    copies, renders, deleted = [], [], []

    def apply(edl, reason):
        row.update(version=row['version'] + 1, json=edl)
        return f"EDL v{row['version']}"

    def baseline():
        ctx.last_preview = {'edl_version': row['version'], 'render_asset_id': 9}
        return [], [], {'how': 'chain'}, 'comparison'

    def run(fn, *args):
        if fn.__name__ == 'get_asset':
            return {'storage_key': 'm/7/first.mp4'}
        assert fn.__name__ == 'carry_preview'
        assert args[:3] == (7, 8, 4)
        return {'id': 10} if carried else None

    ctx = SimpleNamespace(project_id=7, latest_edl=lambda: row, apply_score=apply, director_version=2,
                          last_preview={'edl_version': 2, 'render_asset_id': 8, 'duration_s': 9.0, 'quality': quality})
    light = {'class': 'light_touch', 'program_s': 10, 'shots_added': 0, 'camera_moves_added': 0, 'taste': {}}
    monkeypatch.setattr(floor, 'measure', lambda *a: light)
    monkeypatch.setattr(storage, 'copy_object', copy or (lambda a, b: copies.append((a, b))))
    monkeypatch.setattr(storage, 'delete_keys', lambda keys: deleted.extend(keys))
    monkeypatch.setattr(first_cut, '_render_cut', lambda *a: renders.append(1) or 'rendered again')
    out = floor.choose(ctx, SimpleNamespace(run=run), 0, {'json': {'keep': [[0, 10]]}}, [], [],
                       {'how': 'director'}, 'first render', baseline)
    return ctx, out, copies, renders, deleted


def test_the_winning_film_is_not_rendered_a_second_time(monkeypatch):
    ctx, out, copies, renders, deleted = _run(monkeypatch, carried=True)
    assert renders == [] and deleted == []
    assert out[-1] == 'first render'
    assert ctx.last_preview == {'edl_version': 4, 'render_asset_id': 10, 'duration_s': 9.0, 'quality': 'approval'}
    (src, dst), = copies
    assert src == 'm/7/first.mp4' and dst != src and dst.startswith('m/7/') and dst.endswith('.mp4')


def test_a_restore_that_changed_the_film_is_rendered(monkeypatch):
    ctx, out, copies, renders, deleted = _run(monkeypatch, carried=False)
    assert renders == [1] and out[-1] == 'rendered again'
    assert deleted == [copies[0][1]]


def test_a_failed_copy_or_a_draft_is_rendered(monkeypatch):
    def broken(a, b):
        raise OSError('store away')
    assert _run(monkeypatch, carried=True, copy=broken)[3] == [1]
    assert _run(monkeypatch, carried=True, quality='draft')[3] == [1]


def _answers(monkeypatch, texts, spend=0.0):
    from score import call
    seen = []

    def stream(model, system, content, deadline=None, **kw):
        seen.append(deadline - time.monotonic())
        return SimpleNamespace(text=texts[min(len(seen), len(texts)) - 1])
    monkeypatch.setattr(call, 'stream', stream)
    return seen


def test_the_pick_keeps_its_seconds_when_the_ranking_was_slow(monkeypatch):
    from score import bed
    seen = _answers(monkeypatch, ['{"option": 3, "why": "fits"}'])
    now = [100.0]
    monkeypatch.setattr(bed.time, 'monotonic', lambda: now[0])
    ask = bed._pick_call('m', 100.0 + 12.0)
    now[0] += 5.8                       # a busy box ranks the library
    assert ask('s', 'u', {}) == {'option': 3, 'why': 'fits'}
    assert seen == [pytest.approx(6.0)]


@pytest.mark.parametrize('bad', ['', '{"option": null, "why": "x"}', 'the third one'])
def test_an_unreadable_pick_is_asked_once_more(monkeypatch, bad):
    from score import bed
    seen = _answers(monkeypatch, [bad, '{"option": 2, "why": "fits"}'])
    assert bed._pick_call('m', time.monotonic() + 12.0)('s', 'u', {})['option'] == 2
    assert len(seen) == 2
    seen = _answers(monkeypatch, [bad])
    with pytest.raises((ValueError, TypeError)):
        bed._pick_call('m', time.monotonic() + 12.0)('s', 'u', {})
    assert len(seen) == 2               # then the signal's choice stands
