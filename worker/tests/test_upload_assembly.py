import pytest
from upload_assembly import sequence, candidates


def test_seven_uploads_build_the_whole_timed_program_on_beats():
    pool = [({"kind":"video_clip","storage_key":str(i)}, [(1.,6.,0.,12.)])
            for i in range(7)]
    beats = [i*.52 for i in range(80)]
    items = sequence(pool, 35., 3., beats)
    assert len({i["asset_key"] for i in items}) == 7
    assert sum(i["duration_s"] for i in items) == pytest.approx(35.)
    assert all(i["at_output_s"] in [round(b,2) for b in beats] for i in items)
    assert all(i["source_start_s"]+i["duration_s"] <= 12. for i in items)


def test_subject_selected_from_two_distinct_indexed_shots(tmp_path):
    from types import SimpleNamespace
    asset = {"kind": "video_clip","duration_s":10.}
    index = {"shots":[{"start":0.,"end":5.},{"start":5.,"end":10.}],
             "spatial":{"samples":[{"t":3.,"edge_density":.8,"faces":[[.2,.2,.3,.3]]}]}}
    selected = candidates(SimpleNamespace(workdir=str(tmp_path)), asset, index, 7.2)
    assert selected[0][1:] == (7.2,5.,10.)
