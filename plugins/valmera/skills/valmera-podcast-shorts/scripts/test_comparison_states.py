from wf1_display import viewer_text


def test_comparison_copy_follows_the_two_spoken_sentences():
    words = [dict(seg=0), dict(seg=0), dict(seg=1), dict(seg=1)]
    rows = [dict(first=0, last=1, text="Missing practice"),
            dict(first=1, last=2, text="Off the team"),
            dict(first=2, last=3, text="Off the team", picture="team sheet")]
    assert viewer_text(rows, words) == [dict(rows[0], seg=0), dict(rows[2], seg=1)]
