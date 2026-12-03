#!/usr/bin/env python3
"""Manually preview or queue verified legacy ZIP WAI inference, one encounter at a time."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import logging
import os
import re
from pathlib import Path
import sys
import time
from uuid import uuid4

REPO=Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0,str(REPO))

from db_transaction_manager import transaction_scope
from models import User
from remote_inference.legacy_zip import service
from utils.log_sanitize import sanitize_log_value


@dataclass(frozen=True)
class PlannedEncounter:
    id: int
    uuid: str
    image_count: int
    workflows: tuple[str, ...]


class RunError(ValueError):
    pass


def resolve_user(username):
    with transaction_scope() as db:
        user=db.query(User).filter(User.username==username).first()
        if not user or not user.is_active:
            raise RunError('Choose an existing active account with --user.')
        return user.id


@contextmanager
def private_log(path):
    descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    logger=logging.getLogger('legacy_zip_wai_cli.'+uuid4().hex)
    logger.setLevel(logging.INFO)
    logger.propagate=False
    formatter=logging.Formatter('%(asctime)s UTC %(message)s',datefmt='%Y-%m-%d %H:%M:%S')
    formatter.converter=time.gmtime
    with os.fdopen(descriptor,'w') as stream:
        handlers=[logging.StreamHandler(sys.stdout),logging.StreamHandler(stream)]
        for handler in handlers:
            handler.setFormatter(formatter);logger.addHandler(handler)
        try:
            yield logger
        finally:
            for handler in handlers:
                handler.flush();logger.removeHandler(handler);handler.close()


def collect_plan(user_id,filters,workflows,status,limit,logger=None):
    """Snapshot IDs before submitting: completed jobs cannot shift pagination."""
    planned=[]
    skipped=Counter()
    page=1
    while True:
        result=service.list_candidates(user_id,replace(filters,page=page,status='all'))
        if logger is not None:
            logger.info('Scanning candidate page=%s | matching encounters=%s | selected so far=%s',page,result.total,len(planned))
        for row in result.rows:
            if (row.age is not None and (isinstance(row.age, bool) or not isinstance(row.age, int) or not 0 <= row.age <= 120)) or row.sex not in (None, 'male', 'female', 'other'):
                skipped['missing_or_invalid_age_sex']+=1
                continue
            needed=[]
            for workflow in workflows:
                details=row.workflows[workflow]
                state=details['status']
                complete=state=='success' or (workflow=='dr_dme' and state=='partial')
                if state in ('queued','presigning','uploading','submitting','processing','running'):
                    skipped['active']+=1
                    continue
                if status=='failed' and state!='failed':
                    continue
                if status=='unfinished' and complete:
                    continue
                needed.append(workflow)
            if not needed:
                skipped['already_complete_or_status']+=1
                continue
            if any(not row.workflows[w]['eligible'] for w in needed):
                skipped['ineligible']+=1
                for workflow in needed:
                    for issue in {re.sub(r'^Image \S+ ', 'Image ', reason) for reason in row.workflows[workflow]['issues']}:
                        skipped[f'{workflow}: {issue}']+=1
                continue
            planned.append(PlannedEncounter(row.id,row.uuid,row.image_count,tuple(needed)))
            if limit is not None and len(planned)>=limit:
                return tuple(planned),skipped
        if page*result.page_size>=result.total or not result.rows:
            return tuple(planned),skipped
        page+=1


def wait_for_job(user_id,token,expected,poll_seconds,timeout_seconds,logger,prefix):
    deadline=time.monotonic()+timeout_seconds
    previous=None
    heartbeat=time.monotonic()
    while True:
        job=service.get_job(user_id,token)
        actual={(item['encounter_id'],item['workflow']) for item in job['items']}
        if actual!=expected:
            raise RunError(f'Account already has another active job ({token}); wait for it to finish and rerun.')
        states=tuple((item['workflow'],item['state']) for item in job['items'])
        now=time.monotonic()
        if states!=previous or now-heartbeat>=30:
            logger.info('%s | job=%s | %s | %s',prefix,sanitize_log_value(token),sanitize_log_value(job['status']),', '.join(f'{workflow}={state}' for workflow,state in states))
            previous=states;heartbeat=now
        if job['status'] in ('done','partial','error'):
            return job
        if job['status'] not in ('queued','processing'):
            raise RunError(f'Unexpected job state; inspect job {token}.')
        if now>=deadline:
            raise RunError(f'Timeout waiting for job {token}; it remains active. No further encounters submitted.')
        time.sleep(poll_seconds)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user',required=True,help='Existing username whose normal classical lab/hospital scope is enforced.')
    parser.add_argument('--workflow',choices=('dr_dme','glaucoma','both'),default='both')
    parser.add_argument('--limit',type=int,help='Maximum eligible encounters to process, e.g. 50/100/500.')
    parser.add_argument('--start',help='Inclusive capture date YYYY-MM-DD.')
    parser.add_argument('--end',help='Inclusive capture date YYYY-MM-DD.')
    parser.add_argument('--lab-id',type=int)
    parser.add_argument('--status',choices=('unfinished','failed','all'),default='unfinished')
    parser.add_argument('--apply',action='store_true',help='Queue inference; default is a read-only preview.')
    parser.add_argument('--poll-seconds',type=int,default=5)
    parser.add_argument('--timeout-seconds',type=int,default=3600,help='Maximum wait per encounter job; timeout stops new submissions.')
    parser.add_argument('--stop-on-error',action='store_true')
    parser.add_argument('--log-file',type=Path)
    args=parser.parse_args(argv)
    if (args.limit is not None and args.limit<1) or args.poll_seconds<1 or args.timeout_seconds<1:
        parser.error('Limits and polling/timeout intervals must be positive.')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    path=args.log_file or Path('/tmp')/f'legacy_zip_wai_{stamp}.log'
    token=None
    with private_log(path) as logger:
        try:
            user_id=resolve_user(args.user)
            filters=service.Filters.parse({'start':args.start,'end':args.end,'lab_id':args.lab_id})
            workflows=('dr_dme','glaucoma') if args.workflow=='both' else (args.workflow,)
            logger.info('Mode=%s | user=%s | workflow=%s | log=%s', 'APPLY' if args.apply else 'PREVIEW',sanitize_log_value(args.user),args.workflow,path)
            plan,skipped=collect_plan(user_id,filters,workflows,args.status,args.limit,logger=logger)
            total=len(plan)
            logger.info('Selected=%s encounters | skipped counts=%s',total,sanitize_log_value(dict(skipped),max_len=8000))
            counts=Counter()
            for index,row in enumerate(plan,1):
                prefix=f'Encounter {index} of {total} | id={row.id} | uuid={row.uuid}'
                if not args.apply:
                    logger.info('%s | PREVIEW | images=%s | workflows=%s',prefix,row.image_count,','.join(row.workflows))
                    continue
                selection=service.ManualSelection((row.id,),row.workflows)
                try:
                    token=service.create_job(user_id,selection)
                    job=wait_for_job(user_id,token,{(row.id,w) for w in row.workflows},args.poll_seconds,args.timeout_seconds,logger,prefix)
                except service.LegacyError as exc:
                    logger.error('%s | ERROR | %s',prefix,sanitize_log_value(str(exc),max_len=1000))
                    counts['error']+=1
                    if exc.status in (403,404,503) or args.stop_on_error:
                        return 1
                    continue
                counts[job['status']]+=1
                for item in job['items']:
                    detail=item['detail']
                    logger.info('%s | workflow=%s | %s | %s',prefix,item['workflow'],item['state'],sanitize_log_value(detail.get('message') or detail.get('status') or detail.get('error_code') or '',max_len=1000))
                    for image in detail.get('images',[]):
                        logger.info('%s | image_id=%s | %s | %s',prefix,image.get('image_id'),sanitize_log_value(image.get('status')),sanitize_log_value(image.get('message'),max_len=1000))
                logger.info('%s | COMPLETE | done=%s partial=%s failed=%s',prefix,counts['done'],counts['partial'],counts['error'])
                token=None
                if job['status'] in ('partial','error') and args.stop_on_error:
                    break
            logger.info('FINISHED | selected=%s | mode=%s | done=%s partial=%s failed=%s',total,'APPLY' if args.apply else 'PREVIEW',counts['done'],counts['partial'],counts['error'])
            return 1 if counts['partial'] or counts['error'] else 0
        except KeyboardInterrupt:
            logger.info('INTERRUPTED | current job=%s continues in Celery; wait for it to finish before rerunning.',token or 'none')
            return 130
        except (RunError,service.LegacyError) as exc:
            logger.error('%s',sanitize_log_value(str(exc),max_len=1000))
            return 1
        except Exception as exc:
            logger.error('Stopped: %s; current job=%s. No further encounters submitted.',type(exc).__name__,token or 'none')
            return 1


if __name__=='__main__':
    raise SystemExit(main())
