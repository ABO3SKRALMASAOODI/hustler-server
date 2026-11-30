from test_scene_fixture import check_display
from test_wf1_take import quiet_engines
import wf1_short  # Load the workflow paths used by the compositor.


def test_second_estimate_lands_only_on_its_own_clause(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['Now they might be running a half dozen agents.', 'They could be running a dozen agents.'],
        1, '12 agents')


def test_retained_product_quote_reopens_only_its_own_publisher(tmp_path, monkeypatch):
    import wf1_review_frame as frame
    seen = []
    def select(pack, window, source, *args):
        seen.append(source["url"])
        return True
    monkeypatch.setattr(frame, "selected_frame", select)
    page = "https://publisher.example/release"
    window = dict(name="App", single_action=True, reuse_excerpt=dict(path="approved.png"))
    pack = dict(coverage=dict(windows=[window],named=[{"is":"product","name":"App"}]),
                pictures={"App":[dict(path="approved.png",page=page,document=dict(words="prior quote"))]},
                referent_research=dict(references=[dict(windows=[0],sources=[
                    dict(url="https://another.example/post",publication_date="2026-10-13"),
                    dict(url=page,publication_date="2026-10-12")])]))
    assert frame.add_reviews(pack,tmp_path,None,retained_only=True) == 1
    assert seen == [page]
    window["example"] = dict(review=dict(first=12))
    assert frame.add_reviews(pack,tmp_path,None,retained_only=True) == 0
