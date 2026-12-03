from types import SimpleNamespace
import logging

import pytest

from scripts import run_legacy_zip_wai as script


def row(eid,status='pending',eligible=True):
    detail=lambda: {'status':status,'eligible':eligible,'issues':[] if eligible else ['Missing age.']}
    return SimpleNamespace(id=eid,uuid=f'encounter-{eid}',image_count=2,age=55,sex='female',workflows={'dr_dme':detail(),'glaucoma':detail()})


@pytest.fixture
def cli(monkeypatch,tmp_path):
    monkeypatch.setattr(script,'resolve_user',lambda username:42)
    monkeypatch.setattr(script.service,'list_candidates',lambda uid,filters:SimpleNamespace(rows=(row(1),row(2)),page_size=25,total=2))
    calls=[]
    selections={}
    def create(uid,selection):
        token=f'job-{selection.encounter_ids[0]}'
        calls.append(selection);selections[token]=selection
        return token
    monkeypatch.setattr(script.service,'create_job',create)
    def get(uid,token):
        selection=selections[token]
        return {'token':token,'status':'done','items':[{'encounter_id':selection.encounter_ids[0],'workflow':w,'state':'ok','detail':{'status':'success'}} for w in selection.workflows]}
    monkeypatch.setattr(script.service,'get_job',get)
    return calls,tmp_path


def test_default_preview_does_not_queue_and_limits_encounters(cli,capsys):
    calls,path=cli
    assert script.main(['--user','main_admin','--limit','1','--log-file',str(path/'preview.log')])==0
    assert not calls
    output=capsys.readouterr().out
    assert 'Encounter 1 of 1' in output and 'PREVIEW' in output
    assert 'Encounter 2' not in output


def test_apply_runs_sequential_jobs_for_both_with_private_logs_and_no_gap(cli,monkeypatch,capsys):
    calls,path=cli
    sleeps=[]
    monkeypatch.setattr(script.time,'sleep',lambda seconds:sleeps.append(seconds))
    logfile=path/'apply.log'
    assert script.main(['--user','main_admin','--apply','--log-file',str(logfile)])==0
    assert [s.encounter_ids for s in calls]==[(1,),(2,)]
    assert all(s.workflows==('dr_dme','glaucoma') for s in calls)
    assert not sleeps
    assert logfile.stat().st_mode & 0o777==0o600
    assert 'Encounter 2 of 2' in capsys.readouterr().out


def test_plan_snapshots_all_pages_and_skips_complete_active_or_ineligible(monkeypatch):
    rows=(row(1,'success'),row(2,'pending',False),row(3,'submitting'),row(4,'failed'))
    seen=[]
    def listing(uid,filters):
        seen.append((filters.page,filters.status))
        return SimpleNamespace(rows=rows[(filters.page-1)*2:filters.page*2],page_size=2,total=4)
    monkeypatch.setattr(script.service,'list_candidates',listing)
    plan,skipped=script.collect_plan(42,script.service.Filters(),('dr_dme','glaucoma'),'unfinished',None)
    assert [r.id for r in plan]==[4]
    assert seen==[(1,'all'),(2,'all')]
    assert skipped['ineligible']==1 and skipped['active']>0


def test_completed_dr_does_not_block_glaucoma_on_rerun(monkeypatch):
    candidate=row(1)
    candidate.workflows['dr_dme'].update(status='partial',eligible=False,issues=['Missing age.'])
    monkeypatch.setattr(script.service,'list_candidates',lambda *a:SimpleNamespace(rows=(candidate,),page_size=25,total=1))
    plan,_=script.collect_plan(42,script.service.Filters(),('dr_dme','glaucoma'),'unfinished',None)
    assert plan[0].workflows==('glaucoma',)


def test_wait_for_job_tracks_queued_processing_and_terminal(monkeypatch):
    expected={(1,'glaucoma')}
    responses=iter([{'status':state,'items':[{'encounter_id':1,'workflow':'glaucoma','state':item}]} for state,item in [('queued','queued'),('processing','processing'),('done','ok')]])
    monkeypatch.setattr(script.service,'get_job',lambda *a:next(responses))
    sleeps=[];monkeypatch.setattr(script.time,'sleep',lambda seconds:sleeps.append(seconds))
    assert script.wait_for_job(42,'job',expected,5,60,logging.getLogger('test.wait'),'Encounter 1')['status']=='done'
    assert sleeps==[5,5]


def test_existing_unrelated_active_job_stops_new_dispatch(cli,monkeypatch):
    calls,path=cli
    monkeypatch.setattr(script.service,'get_job',lambda *a:{'status':'processing','items':[{'encounter_id':999,'workflow':'glaucoma','state':'processing'}]})
    assert script.main(['--user','main_admin','--apply','--log-file',str(path/'active.log')])==1
    assert len(calls)==1


def test_provider_failure_can_stop_after_first_job(cli,monkeypatch):
    calls,path=cli
    monkeypatch.setattr(script.service,'get_job',lambda *a:{'status':'error','items':[{'encounter_id':1,'workflow':w,'state':'error','detail':{'message':'grading_failed'}} for w in ('dr_dme','glaucoma')]})
    assert script.main(['--user','main_admin','--apply','--stop-on-error','--log-file',str(path/'error.log')])==1
    assert len(calls)==1


def test_timeout_stops_without_submitting_another_encounter(cli,monkeypatch):
    calls,path=cli
    monotonic=iter([0,0,2])
    monkeypatch.setattr(script.time,'monotonic',lambda:next(monotonic))
    monkeypatch.setattr(script.service,'get_job',lambda *a:{'status':'processing','items':[{'encounter_id':1,'workflow':w,'state':'processing'} for w in ('dr_dme','glaucoma')]})
    assert script.main(['--user','main_admin','--apply','--timeout-seconds','1','--log-file',str(path/'timeout.log')])==1
    assert len(calls)==1


def test_interruption_leaves_accepted_job_running(cli,monkeypatch):
    calls,path=cli
    def interrupt(*a):raise KeyboardInterrupt()
    monkeypatch.setattr(script.service,'get_job',interrupt)
    assert script.main(['--user','main_admin','--apply','--log-file',str(path/'interrupt.log')])==130
    assert len(calls)==1


@pytest.mark.parametrize('age,sex',[(True,'male'),(-1,'male'),(121,'female'),(55,'unknown')])
def test_cli_requires_valid_age_sex_for_all_requested_models(monkeypatch,age,sex):
    candidate=row(1)
    candidate.age=age;candidate.sex=sex
    monkeypatch.setattr(script.service,'list_candidates',lambda *a:SimpleNamespace(rows=(candidate,),page_size=25,total=1))
    plan,skipped=script.collect_plan(42,script.service.Filters(),('glaucoma',),'unfinished',None)
    assert not plan and skipped['missing_or_invalid_age_sex']==1


@pytest.mark.parametrize('age,sex', [(None, 'female'), (55, None), (None, None)])
def test_missing_demographics_use_shared_request_policy(monkeypatch, age, sex):
    candidate = row(1)
    candidate.age, candidate.sex = age, sex
    monkeypatch.setattr(script.service, 'list_candidates', lambda *a: SimpleNamespace(rows=(candidate,), page_size=25, total=1))
    plan, skipped = script.collect_plan(42, script.service.Filters(), ('dr_dme',), 'unfinished', None)
    assert len(plan) == 1 and not skipped


def test_skip_summary_groups_image_reasons_without_uuids(monkeypatch):
    candidate=row(1,eligible=False)
    candidate.workflows['dr_dme']['issues']=['Image uuid-one needs an unambiguous OD/OS label.','Image uuid-two needs an unambiguous OD/OS label.']
    monkeypatch.setattr(script.service,'list_candidates',lambda *a:SimpleNamespace(rows=(candidate,),page_size=25,total=1))
    _,skipped=script.collect_plan(42,script.service.Filters(),('dr_dme',),'unfinished',None)
    assert skipped['dr_dme: Image needs an unambiguous OD/OS label.']==1
    assert 'uuid-one' not in str(skipped) and 'uuid-two' not in str(skipped)
