"""An approval preview that cannot finish inside its own time limit is drawn
from the proxy at once (ticket #419, job 146508: an 8K upload's 24-minute film
ran the whole 3,487 s limit, was killed, and only then drew the draft)."""
import pytest

import config
import db
import media
import renderer
from schemas import default_edl


def film(*keep):
    out = default_edl(keep[-1][1])
    out["keep"] = [list(k) for k in keep]
    return out


JOB_146508 = film((0.0, 244.335), (244.655, 526.64), (527.12, 1264.775),
                  (1265.775, 1445.28))


class Db:
    def __init__(self, fps=30.0):
        self.fps, self.reads = fps, 0

    def run(self, fn, *_args):
        assert fn is db.get_index_by_sha
        self.reads += 1
        return {"json": {"video": {"fps": self.fps}}}


@pytest.fixture(autouse=True)
def box(monkeypatch):
    monkeypatch.setenv("EXECUTOR_PROVIDER", "box")
    token = renderer._RENDER_JOB_TYPE.set("preview")
    yield
    renderer._RENDER_JOB_TYPE.reset(token)


def outruns(edl, w, h, fps=30.0):
    return renderer._approval_outruns_its_budget(
        Db(fps), edl, {"width": w, "height": h, "sha256": "s"})


@pytest.mark.parametrize("fps", [30.0, 60.0])
def test_the_8k_film_that_ran_out_of_time_is_drawn_from_the_proxy(fps):
    assert outruns(JOB_146508, 7680, 4320, fps)


@pytest.mark.parametrize("edl, w, h, job", [
    (film((0, 931)), 3840, 2160, 142569),       # finished in 1,120 s
    (film((0, 3171)), 1920, 1080, 142779),      # finished in 3,682 s
    (film((0, 3515)), 1920, 1080, 135197),      # finished in 702 s
    (film((0, 549)), 3840, 2160, 144417),
    (film((0, 60)), 7680, 4320, None),
])
def test_an_approval_that_can_finish_keeps_the_original(edl, w, h, job):
    assert not outruns(edl, w, h)


def test_only_the_kept_seconds_count():
    """The renderer seeks past what the edit drops (job 139264: 29 s kept
    across 2,270 s took 47 s)."""
    assert not outruns(film((0, 15), (1430, 1445)), 7680, 4320)


def test_an_ordinary_render_costs_no_extra_read():
    fake = Db()
    assert not renderer._approval_outruns_its_budget(
        fake, film((0, 60)), {"width": 1920, "height": 1080, "sha256": "s"})
    assert fake.reads == 0


def test_an_unmeasured_source_is_rendered_as_asked():
    ask = renderer._approval_outruns_its_budget
    assert not ask(Db(), JOB_146508, {"width": None, "height": None,
                                      "sha256": "s"})
    assert not ask(Db(), JOB_146508, {"sha256": "s"})


def _job(monkeypatch, *, proxy=True):
    """The real job, up to its first look at stored renders: what quality is it
    asking for by then?"""
    seen = []

    class WorkerDb:
        def run(self, fn, *args):
            if fn is db.render_account:
                return True, "ai"
            if fn is db.video_settings:
                return {}
            if fn is db.get_edl_version:
                return {"json": JOB_146508}
            if fn is db.get_index_by_sha:
                return {"json": {"video": {"fps": 30.0}}}
            if fn is db.latest_asset:
                if args[-1] == "proxy" and not proxy:
                    return None
                return {"id": 1, "sha256": "source", "storage_key": args[-1],
                        "width": 7680, "height": 4320, "meta": {}}
            raise AssertionError(fn)

    class Seen(Exception):
        pass

    def stored(*_a, **_k):
        seen.append(renderer._PREVIEW_QUALITY.get())
        raise Seen

    monkeypatch.setattr(renderer.storage, "exists", lambda _key: True)
    monkeypatch.setattr(renderer, "_stored_render", stored)

    def go(**job):
        with pytest.raises(Seen):
            renderer.run_render_job(WorkerDb(), {
                "id": 146508, "project_id": 7, "user_id": 3,
                "payload": {"edl_version": 33, "quality": "approval"}, **job})
        return seen[-1]
    return go


def test_the_job_goes_straight_to_the_draft(monkeypatch):
    assert _job(monkeypatch)(type="preview") == "draft"


def test_without_a_proxy_the_original_is_still_tried(monkeypatch):
    assert _job(monkeypatch, proxy=False)(type="preview") == "approval"


def test_a_final_never_reads_the_budget(monkeypatch):
    def never(*_a):
        raise AssertionError("a final export keeps the original")
    monkeypatch.setattr(renderer, "_approval_outruns_its_budget", never)
    _job(monkeypatch)(type="final")


def test_a_failed_approval_keeps_its_reason(monkeypatch, capsys):
    def run(_db, _job):
        if renderer._PREVIEW_QUALITY.get() == "approval":
            raise media.MediaError("ffmpeg killed: wall-clock 3487s exceeded")
        return {"render_asset_id": 1}
    monkeypatch.setattr(renderer, "_run_render_job", run)
    out = renderer.run_render_job(None, {
        "id": 9, "type": "preview", "payload": {"quality": "approval"}})
    assert out["recovered_from"] == "approval_render_failed"
    assert "wall-clock 3487s" in out["approval_attempt_error"]
    assert "wall-clock 3487s" in capsys.readouterr().out


def test_the_rate_is_the_fastest_measured_pass():
    assert config.APPROVAL_MIN_S_PER_GPX <= 2.83
