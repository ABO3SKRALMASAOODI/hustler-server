"""The first cut says the bars are cropped only when the stored zoom crops them (p6936, #1094)."""
import first_cut


class Ctx:
    def __init__(self):
        self.edl = {"keep": [[0.0, 30.0]], "effects": {"zooms": []}}

    def latest_edl(self):
        return {"version": 1, "json": self.edl}


def _deband(monkeypatch, stored):
    ctx = Ctx()
    monkeypatch.setattr(first_cut, "_band_frames", lambda c: [object()] * 12)
    monkeypatch.setattr(first_cut, "static_bands", lambda f: [0.1111, 0.8889])

    def run(c, steps, name, args, started):
        c.edl["effects"]["zooms"].append(dict(args, strength=stored, id="z1"))
        return "EDL v2 ok"
    monkeypatch.setattr(first_cut, "_run", run)
    import schemas
    monkeypatch.setattr(schemas, "program_duration", lambda j: 30.0)
    return first_cut.deband(ctx, [], 0.0)


def test_a_zoom_lowered_below_the_bars_is_not_called_a_crop(monkeypatch):
    res, bands = _deband(monkeypatch, 0.02)
    assert res and bands is None


def test_a_zoom_that_removes_the_bars_is(monkeypatch):
    res, bands = _deband(monkeypatch, 0.29)
    assert bands == [0.1111, 0.8889]
