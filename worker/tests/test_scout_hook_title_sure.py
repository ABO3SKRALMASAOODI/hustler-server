"""The scout titles only what it can see for certain (p5750, q1224-land-g).

p5750's upload is tagged to play rotated 90 degrees, so every board frame was sideways. Asked for a title on every
film, the scout named a shape it guessed at, "Dark animal between wooden rails", and the first cut opened on that
black card over a person on a swing. The schema now lets the title be null and says when it must be.
"""
from score import scout


def test_the_schema_lets_the_title_be_null():
    line = next(l for l in scout.SYSTEM.splitlines() if l.lstrip().startswith('"hook_title"'))
    assert "or null" in line


def test_the_scout_is_told_when_to_leave_the_title_out():
    rule = next(p for p in scout.SYSTEM.split("\n\n") if p.startswith("hook_title:"))
    for case in ("sideways", "too dark", "cannot name for certain", "null"):
        assert case in rule
