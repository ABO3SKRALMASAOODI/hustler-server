"""Span checks forgive one centisecond of float drift (job 110299, 25 Oct 2026)."""
import pytest
import schemas
import config


def test_one_centisecond_overrun_passes_despite_float_drift():
    # 7.47 + 0.01 == 7.4799999… in binary floats; 7.48 must still pass.
    assert schemas._check_span("texts[0]", 1.0, 7.48, 7.47, min_len=0.3) == 7.48


def test_real_overrun_still_raises():
    with pytest.raises(schemas.EDLValidationError):
        schemas._check_span("texts[0]", 1.0, 7.50, 7.47, min_len=0.3)


@pytest.mark.parametrize("duration,start,length", [(1.22, 1.0, 0.23), (7.47, 0.0, 7.48)])
def test_overlay_centisecond_boundary_survives_float_drift(duration, start, length):
    edl = {"keep": [[0, duration]], "overlays": [{
        "id": "edge", "asset_key": "originals/proof.mp4", "kind": "video",
        "start": start, "duration_s": length, "x": 0.5, "y": 0.5, "scale": 1,
    }]}
    result = schemas.validate_edl(edl, duration)
    assert result.overlays[0].duration_s == length


def test_overlay_overrun_is_held_to_the_program_end():
    # #2666: an overlay a sliver past the end was refused three times in a
    # row and the request never landed. It is now held to the end instead.
    edl = {"keep": [[0, 1.22]], "overlays": [{
        "id": "edge", "asset_key": "originals/proof.mp4", "kind": "video",
        "start": 1, "duration_s": 0.24, "x": 0.5, "y": 0.5, "scale": 1,
    }]}
    assert schemas.validate_edl(edl, 1.22).overlays[0].duration_s == 0.22


def test_overlay_past_end_trims_its_keyframes():
    edl = {"keep": [[0, 3.0]], "overlays": [{
        "id": "o", "asset_key": "originals/proof.mp4", "kind": "image",
        "start": 0, "duration_s": 3.02,
        "scale": [{"t": 0, "v": 0.4}, {"t": 3.02, "v": 0.8}],
    }]}
    ov = schemas.validate_edl(edl, 3.0).overlays[0]
    assert ov.duration_s == 3.0
    assert max(k.t for k in ov.scale) <= 3.0


def test_overlay_shorter_than_floor_is_held_for_the_floor():
    edl = {"keep": [[0, 5.0]], "overlays": [{
        "id": "o", "asset_key": "originals/proof.mp4", "kind": "image",
        "start": 1, "duration_s": 0.05,
    }]}
    assert schemas.validate_edl(edl, 5.0).overlays[0].duration_s == 0.2


def test_preview_check_has_room_for_many_windows():
    # A 150 s program checked in ~25 windows needs more than 300 s on 2 vCPU.
    assert config.executor_timeout_for("preview_check") >= 900
    assert config.cloudflare_timeout_for("preview_check") >= 900


def test_subject_radius_in_pixels_is_converted():
    from fx_schemas.subject import SubjectFx
    fields = SubjectFx.model_fields
    assert "radius" in fields
    assert abs(SubjectFx._radius_in_pixels(30) - 30 / 1080) < 1e-9
    assert SubjectFx._radius_in_pixels(500) == 0.15
    assert SubjectFx._radius_in_pixels(0.05) == 0.05


def test_tool_commits_more_than_64_operations(monkeypatch):
    import edit_batch
    from tools_ext import _write
    calls = []

    def fake_apply(before, ops, duration, keys, notes=None):
        assert 1 <= len(ops) <= 64
        calls.append(len(ops))
        return {"n": (before.get("n", 0) + len(ops))}

    class Ctx:
        project_id, duration = 1, 10.0
        class db:
            @staticmethod
            def run(fn, *a):
                return set()
        def latest_edl(self):
            return {"json": {"n": 0}, "version": 3}
        def write_edl(self, updated, summary):
            return f"EDL v3 -> v4: {updated['n']}"

    monkeypatch.setattr(edit_batch, "apply_batch", fake_apply)
    out = _write.commit(Ctx(), [{"op": i} for i in range(150)], "many")
    assert calls == [64, 64, 22] and out.endswith(": 150")
