from wf1_source_frame import bind


def test_source_read_keeps_the_switch_and_the_same_pending_item():
    words = [dict(w=str(i), start=i/4, end=(i+1)/4) for i in range(87)]
    example = dict(first=0, pivot=6, switch=11, item_at=14, gesture=50, after=65,
                   return_at=70, last=86, before="Trace the work", alternative="Assign blame",
                   item="Data item", state="Pending", outcome="Still pending",
                   subject=[0,.03,1,1], action=[.025,.06,.94,1])
    windows = [dict(first=55,last=59),dict(first=60,last=71),dict(first=72,last=84)]
    result = bind(dict(words=words, windows=windows), [], dict(acted_contrast=example,
                  caption_restarts=[dict(fragment=13, question=14, end=17)]))
    assert result.get("acted_contrast") == example
    assert result["replaces"] == [0,2]
    assert result["caption_restarts"] == [dict(fragment=13, question=14, end=17)]


def test_restart_binds_only_consecutive_words_on_the_original_clock():
    from wf1_acted_contrast import restarts

    original = dict(fragment=1, question=2, end=5)
    assert restarts([original, dict(fragment=0, question=2, end=5)], 6) == [original]
