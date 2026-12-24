"""p6728 (#2887): the never-below comparison built a second cut whose
progress lines ("Set the opening line as a title", "Added captions")
reached the customer although the Director's film, with neither, was the
one delivered. The comparison's lines wait for the decision."""
from types import SimpleNamespace

import first_cut
import first_cut_floor as floor


def _ctx(posted):
    row = {'version': 2, 'json': {'keep': [[1, 10]]}}

    def apply(edl, reason):
        row.update(version=row['version'] + 1, json=edl)
        return 'EDL v' + str(row['version'])
    return SimpleNamespace(latest_edl=lambda: row, apply_score=apply,
                           director_version=2, first_cut_q1=True,
                           first_cut_db=None, first_cut_session=None,
                           last_preview={}, project_id=1)


def _reading(cls='light_touch', shots=0):
    return {'class': cls, 'program_s': 10, 'shots_added': shots,
            'camera_moves_added': 0,
            'taste': {'sound_times': [], 'off_edit_steps': 0}}


def _run(monkeypatch, floor_wins):
    posted = []
    import first_cut_speed
    monkeypatch.setattr(first_cut_speed, 'progress',
                        lambda ctx, db, sid, step, label: posted.append(label))
    monkeypatch.setattr(first_cut, '_render_cut', lambda *a: 'preview')
    readings = iter([_reading(), _reading('edited', shots=3)])
    monkeypatch.setattr(floor, 'measure', lambda *a: next(readings))
    # choose() reads the measured decision with its reason (p6842, #2116)
    monkeypatch.setattr(floor, 'prefer_floor_why', lambda c, b: (floor_wins, 'measured'))
    import db
    monkeypatch.setattr(db, 'publish_first_film_comparison',
                        lambda *a: True, raising=False)
    ctx = _ctx(posted)
    worker_db = SimpleNamespace(run=lambda fn, *a: fn(*a))

    def build():
        first_cut._say(ctx, 'captions', 'Added captions')
        return [], [], {'how': 'chain'}, 'floor preview'
    floor.choose(ctx, worker_db, 0, {'json': {'keep': [[0, 10]]}}, [], [],
                 {'how': 'director'}, 'candidate preview', build)
    return posted, ctx


def test_a_comparison_that_loses_posts_nothing(monkeypatch):
    posted, ctx = _run(monkeypatch, False)
    assert posted == []
    assert ctx.first_cut_held_says is None


def test_a_comparison_that_wins_posts_its_lines(monkeypatch):
    posted, ctx = _run(monkeypatch, True)
    assert ctx.first_cut_phases['never_below']['decision'] == 'before_style'
    assert posted == ['Added captions']
