"""Celery tasks for async cloud object storage mirroring & deletion (queue: s3_sync)."""
from __future__ import annotations

import logging
from typing import Any

from celery_app import celery_app
from db_transaction_manager import transaction_scope
from object_storage.sync_service import (
    dispatch_sync_task,
    execute_sync_delete,
    execute_sync_upload,
    scan_or_enqueue_backfill,
    sweep_outbox_items,
)

logger = logging.getLogger(__name__)


@celery_app.task(
    name="celery_tasks.tasks.s3_tasks.sync_media_object_task",
    bind=True,
    acks_late=True,
    max_retries=3,
    default_retry_delay=60,
)
def sync_media_object_task(self, sync_id: int) -> dict[str, Any]:
    """Upload one media/report object variant from local disk to cloud object storage."""
    with transaction_scope() as db:
        result = execute_sync_upload(db, int(sync_id))
    return result


@celery_app.task(
    name="celery_tasks.tasks.s3_tasks.delete_s3_object_task",
    bind=True,
    acks_late=True,
    max_retries=3,
    default_retry_delay=60,
)
def delete_s3_object_task(self, sync_id: int) -> dict[str, Any]:
    """Delete one superseded or hard-deleted cloud object via single DeleteObject."""
    with transaction_scope() as db:
        result = execute_sync_delete(db, int(sync_id))
    return result


@celery_app.task(
    name="celery_tasks.tasks.s3_tasks.sweep_s3_sync_outbox_task",
    bind=True,
    acks_late=True,
)
def sweep_s3_sync_outbox_task(self, limit: int = 200) -> dict[str, Any]:
    """Periodic 15-minute sweeper that dispatches stale pending & retryable failed outbox items."""
    with transaction_scope() as db:
        items = sweep_outbox_items(db, limit=limit)
    dispatched = 0
    for op, sid in items:
        if dispatch_sync_task(op, sid):
            dispatched += 1
    return {"swept": len(items), "dispatched": dispatched}


@celery_app.task(
    name="celery_tasks.tasks.s3_tasks.backfill_object_storage_task",
    bind=True,
    acks_late=True,
)
def backfill_object_storage_task(
    self,
    *,
    file_types: list[str] | None = None,
    project_id: int | None = None,
    batch_size: int = 200,
    max_items: int | None = 2000,
) -> dict[str, Any]:
    """Enqueue a bounded batch of unsynced local objects for cloud mirroring."""
    with transaction_scope() as db:
        stats = scan_or_enqueue_backfill(
            db,
            file_types=tuple(file_types) if file_types else None,
            project_id=project_id,
            batch_size=batch_size,
            max_items=max_items,
            apply=True,
            dispatch_after_commit=True,
        )
    return {
        "enqueued_total": sum(s.enqueued_items for s in stats),
        "by_type": [
            {
                "file_type": s.file_type,
                "candidate_rows": s.candidate_rows,
                "existing_files": s.existing_files,
                "enqueued_items": s.enqueued_items,
            }
            for s in stats
        ],
    }
