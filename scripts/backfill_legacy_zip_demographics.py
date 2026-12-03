#!/usr/bin/env python3
"""Manual-only age/sex OCR fill, one PDF at a time with a one-second gap."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import time

REPO=Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0,str(REPO))
os.environ.setdefault('OMP_THREAD_LIMIT','1')

from report_ocr.backfill import worklist, extract_item, apply_item


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true',help='Write missing fields; default is read-only preview.')
    parser.add_argument('--limit',type=int,help='Process at most this many PDFs.')
    parser.add_argument('--log-file',type=Path,help='Private log path; defaults to a timestamped file in /tmp.')
    args=parser.parse_args(argv)
    if args.limit is not None and args.limit<1:
        parser.error('--limit must be positive')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    path=args.log_file or Path('/tmp')/f'legacy_zip_age_sex_{stamp}.log'
    descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    started=time.monotonic()
    counts=Counter()
    with os.fdopen(descriptor,'w') as logfile:
        def log(message):
            line=f'{datetime.now(timezone.utc).isoformat()} {message}'
            print(line,flush=True)
            logfile.write(line+'\n');logfile.flush()
        log(f'Mode={"APPLY" if args.apply else "PREVIEW"}; gap=1 second; log={path}')
        inventory=worklist(args.limit)
        total=len(inventory.items)
        log(f'PDFs={total}; encounters without available PDF={inventory.without_pdf}; existing values preserved.')
        try:
            for index,item in enumerate(inventory.items,1):
                if index>1:
                    time.sleep(1)
                counts['processed']+=1
                fields=()
                try:
                    demographics=extract_item(item)
                    if not demographics.to_dict():
                        counts['skipped']+=1
                        status='SKIPPED'
                    else:
                        fields=apply_item(item.encounter_id,demographics) if args.apply else tuple(key for key in demographics.to_dict() if key in item.missing_fields)
                        if fields:
                            counts['updated' if args.apply else 'would_update']+=1
                            counts['age_filled']+= 'patient_age_yrs' in fields
                            counts['sex_filled']+= 'sex' in fields
                            status='SUCCESS' if args.apply else 'PREVIEW_CLEAR'
                        else:
                            counts['skipped']+=1
                            status='SKIPPED'
                except Exception as exc:
                    counts['errors']+=1
                    status=f'ERROR ({type(exc).__name__})'
                log(f'PDF {index} of {total} | encounter_id={item.encounter_id} | {status} | fields={",".join(fields) or "none"} | updated={counts["updated"]} would_update={counts["would_update"]} skipped={counts["skipped"]} errors={counts["errors"]}')
            log(f'COMPLETE processed={counts["processed"]}/{total} updated={counts["updated"]} would_update={counts["would_update"]} age_filled={counts["age_filled"]} sex_filled={counts["sex_filled"]} skipped={counts["skipped"]} errors={counts["errors"]} elapsed_seconds={time.monotonic()-started:.1f}')
        except KeyboardInterrupt:
            log('INTERRUPTED; completed per-encounter updates are retained. Rerun to fill remaining fields.')
            return 130
    return 0


if __name__=='__main__':
    raise SystemExit(main())
