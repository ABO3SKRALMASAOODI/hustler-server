"""A finished preview must survive the worker boundary before the final reply."""
import json
from types import SimpleNamespace
import agent_loop


def context(version=47):
    return SimpleNamespace(latest_edl=lambda: {'version':version}, last_preview=None,
        versions_written=[46,47], rendered_versions={47}, checked_versions=set(),
        verification_records={47:{'status':'passed','unresolved_findings':[]}},
        turn_tool_outcomes=[], write_attempts=0, has_main_video=True)


def test_completed_preview_survives_json_checkpoint_and_final_handoff():
    before=context()
    before.last_preview={'edl_version':47,'duration_s':30,'storage_key':'media/7/proof.mp4','quality':'approval'}
    state=json.loads(json.dumps(agent_loop._preview_checkpoint(before)))
    after=context()
    agent_loop._restore_preview_checkpoint(after,state)
    assert after.last_preview==before.last_preview
    assert agent_loop._quality_handoff(after)['export_ready'] is True
    assert agent_loop._turn_completion(after)==('fulfilled',True)


def test_old_preview_cannot_certify_newer_edit():
    before=context();before.last_preview={'edl_version':46,'storage_key':'media/7/old.mp4'}
    after=context();agent_loop._restore_preview_checkpoint(after,agent_loop._preview_checkpoint(before))
    assert agent_loop._quality_handoff(after)['export_ready'] is False
    assert agent_loop._turn_completion(after)[0]=='partial'


def test_open_review_is_not_lost_at_checkpoint():
    before=context();before.last_preview={'edl_version':47}
    before.last_audio_qc_findings=['true peak clipping']
    after=context();after.verification_records={47:{'status':'repair_required','unresolved_findings':[{'message':'true peak clipping'}]}}
    agent_loop._restore_preview_checkpoint(after,agent_loop._preview_checkpoint(before))
    assert agent_loop._quality_handoff(after)['quality_status']=='repair_required'
    assert 'Verification remains open' in agent_loop._disclose_outstanding_quality(after,'Draft saved.')


def test_legacy_checkpoint_with_missing_receipt_adopts_existing_preview(monkeypatch):
    ctx=context();ctx.job={'id':10};ctx.turn_start_edl=None
    calls=[]
    def adopt(c, **kwargs):
        calls.append(kwargs)
        c.last_preview={'edl_version':47,'storage_key':'existing.mp4','cached':True}
        return 'Preview v47 was ALREADY rendered'
    monkeypatch.setattr(agent_loop.agent_tools,'render_preview',adopt)
    monkeypatch.setattr(agent_loop,'_activity',lambda *a,**k:None)
    agent_loop._auto_render_if_needed(ctx,None,1,{})
    assert len(calls)==1 and ctx.last_preview['storage_key']=='existing.mp4'
    agent_loop._auto_render_if_needed(ctx,None,1,{})
    assert len(calls)==1


def test_turn_end_render_still_running_is_not_a_refusal_in_the_feed(monkeypatch):
    """Ticket #1994: the turn-end auto preview of a long film outlived the
    turn's render wait. The feed must say it is rendering, not log a refusal;
    the internal receipt still names the job the request is waiting on."""
    import read_tools
    ctx=context();ctx.job={'id':11};ctx.turn_start_edl=None
    ctx.rendered_versions=set();ctx.versions_written=[47]
    msg=('PREREQUISITE: complete preview for EDL v47 is still running as job 140528. '
         'Call wait_for_job(job_id=140528), then render_preview(complete=true) '
         'to adopt and review the existing result. Do not restart the edit.')
    monkeypatch.setattr(agent_loop.agent_tools,'render_preview',lambda c,**k: msg)
    rows=[]
    monkeypatch.setattr(agent_loop,'_activity',lambda db,sid,name,args,result,**k: rows.append(
        read_tools.activity_row(name,args,result,**k)))
    _latest,note=agent_loop._auto_render_if_needed(ctx,None,1,{})
    content,meta=rows[0]
    assert meta['tool_outcome']['status']=='success'
    assert 'still rendering (job 140528)' in content and 'wait_for_job' not in content
    assert 'attach automatically' in note
    assert ctx.turn_tool_outcomes[-1]['pending_job_id']==140528


def test_turn_end_real_render_failure_still_reaches_the_feed(monkeypatch):
    msg='CORRECTION NEEDED: the render failed on clip 3.'
    assert agent_loop._auto_render_feed_text(msg, 5)==msg
