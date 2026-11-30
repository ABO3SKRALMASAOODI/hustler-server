"""A context-dependent opening and an estimated multiplier from the All-In interview."""
from test_scene_fixture import check_account, check_display
from test_wf1_take import quiet_engines


def test_permission_label_stays_with_the_permission(tmp_path, monkeypatch, quiet_engines):
    check_display(tmp_path, monkeypatch,
        ['That depends on the account you use.', 'This account can read files and cannot change them.', 'We asked her to try again.'],
        1, 'Read-only workspace')


def test_hypothetical_multiplier_is_attributed_to_the_host(tmp_path, monkeypatch, quiet_engines):
    check_account(tmp_path, monkeypatch,
        ['This is a small show.', 'Imagine two hundred thousand people.', 'That is a thousand times as many.'],
        'Host', [(2, 'personal_estimate', 'A thousand times.')],
        dict(url="primary", publisher='Account documentation', supports='The workspace has read-only access.'))


def test_checked_permissions_and_spoken_multiplier_share_the_live_take(tmp_path, monkeypatch, quiet_engines):
    from test_wf1_take import _sup, cuts_two_shot
    import wf1_film as film
    import wf1_coverage
    monkeypatch.setattr(wf1_coverage, "speaker_moves", lambda *a: ([],[]))
    pack = _sup(tmp_path, cuts_two_shot())
    words = pack["words"]["words"]
    words[-3]["w"], words[-2]["w"], words[-1]["w"] = "a", "thousand", "times"
    # The short lead-in previously merged forwards, revealing the multiplier early.
    words[-3].update(start=words[-2]["start"]-.15,end=words[-2]["start"]-.02)
    script = dict(title="Access", source_url="episode",segments=[dict(say=" ".join(w["w"] for w in words if w["seg"]==i)) for i in (0,1)])
    source = dict(url="https://docs.openclaw.ai/gateway/security/tool-permissions",publisher="OpenClaw")
    excerpt = dict(words="Read-only tools + read-only workspace",url=source["url"],speaker="OpenClaw",
                   event="Tool and agent permissions",locator="Per-agent access profiles")
    fact = dict(value=excerpt["words"],excerpt=excerpt,source=source,perspective=dict(stance="concern",speaker="Guest"))
    last=len(words)-1
    pages=[dict(first=1,last=7,facts=[fact]),dict(first=9,last=last,sequence_kind="comparison",
           facts=[dict(source=dict(url="episode"),attribution="Host",value="Small company")],
           sequence=[dict(at=9,label="Small company"),dict(at=last-1,label="Multiplier")])]
    scene,beats=film.build(script,pack,"prints",dict(coverage_final=True,research_facts=pages,
                          caption_ends=[7,8,last-3,last-2,last]))
    assert beats["research_facts"] == pages
    frame=film.Clock.f(words[1]["start"])+film.LEAD_F
    assert any(i["k"] in ("shot","card") and i["pic"]!="plate" and i["f"][0]<=frame<i["f"][1] for i in scene["items"])
    cue=next(i for i in scene["items"] if i.get("role")=="cap" and "thousand" in i["t"])
    onset = film.Clock.f(words[-2]["start"] + film.LEAD_F / film.FPS)-1
    assert onset <= cue["f"][0] <= onset+1
