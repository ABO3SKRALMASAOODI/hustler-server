"""p6714 (#2751, 16 Dec replay: 32 renders of nearly the same 140 s cut in one
turn; production's original turn: 12 renders over 6 slices). Nine ask checks in
a row left "fast-steady-fast pacing" as cannot_tell (no per-section cut
measurement) and "no line cut mid-sentence" open on the product's own 2-word
caption cards. The editor re-cut the footage and rendered again for asks the
footage could not change. The check now has both numbers."""
from score import asks


def test_cut_rate_by_section_reads_fast_steady_fast():
    prog = 140.0
    cuts = [i * 1.0 for i in range(1, 15)]            # 14 cuts in the first 15 s
    cuts += [15.0 + i * 8.0 for i in range(1, 12)]     # every 8 s in the middle
    cuts += [110.0 + i * 1.5 for i in range(1, 20)]    # every 1.5 s in the last 30 s
    edges = [0.0] + sorted(cuts) + [prog]
    shots = list(zip(edges, edges[1:]))
    r = asks.cut_rate_by_section(shots, prog)
    assert r["first_15s"] > r["middle"] < r["last_30s"]
    assert len(r["thirds"]) == 3


def _w(text, t0, t1):
    return {"w": text, "t0": t0, "t1": t1}


INDEX = {"words": [
    _w("Eu", 0.0, 0.3), _w("gasto", 0.35, 0.7), _w("muito.", 0.75, 1.2),
    _w("Seu", 2.0, 2.3), _w("pai", 2.35, 2.6), _w("ligou", 2.65, 3.0), _w("ontem.", 3.05, 3.5),
    _w("Vou", 5.0, 5.3), _w("te", 5.35, 5.5), _w("levar", 5.55, 5.9), _w("agora.", 5.95, 6.4),
]}


def test_cuts_at_sentence_ends_are_not_inside_a_sentence():
    edl = {"keep": [[0.0, 1.4], [5.0, 6.6]]}
    r = asks.cuts_inside_sentences(edl, INDEX)
    assert r == {"cuts": 0, "at": []}


def test_a_cut_that_drops_the_rest_of_a_sentence_is_counted():
    edl = {"keep": [[0.0, 1.4], [2.0, 2.62], [5.0, 6.6]]}   # "Seu pai | ligou ontem." cut
    r = asks.cuts_inside_sentences(edl, INDEX)
    assert r["cuts"] == 1
    assert "pai" in r["at"][0]["words"]


def test_a_stretch_that_starts_after_its_sentence_began_is_counted():
    edl = {"keep": [[0.0, 1.4], [5.52, 6.6]]}               # starts at "levar"
    r = asks.cuts_inside_sentences(edl, INDEX)
    assert r["cuts"] == 1


def test_no_sentence_marks_means_not_measured():
    idx = {"words": [dict(w, w=w["w"].rstrip(".")) for w in INDEX["words"]]}
    assert asks.cuts_inside_sentences({"keep": [[0, 1], [2, 3]]}, idx) is None


def test_the_numbers_reach_the_check():
    edl = {"keep": [[0.0, 1.4], [2.0, 2.62], [5.0, 6.6]]}
    m = asks.measured(edl, shots=[(0.0, 1.4), (1.4, 2.0), (2.0, 3.6)], source_s=7.0, index=INDEX)
    assert m["kept_cuts_inside_a_sentence"]["cuts"] == 1
    assert m["cuts_per_10s"]["whole"] is not None
    assert "kept_cuts_inside_a_sentence" in asks.CHECK_SYSTEM
