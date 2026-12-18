"""Celery entrypoints for IITK API synchronization."""
from __future__ import annotations

from celery_app import celery_app
from iitk_api_integration.service import (
    SELF_HEAL_AUDIT_DAYS,
    SELF_HEAL_DAILY_DAYS,
    queue_active_config_syncs,
    queue_self_heal_syncs,
    recover_stale_config_syncs,
    resync_incomplete_sessions,
    sync_config,
)


@celery_app.task(
    name="celery_tasks.tasks.iitk_tasks.run_iitk_config_sync_task",
    bind=True,
    acks_late=True,
)
def run_iitk_config_sync_task(
    self, config_id: int, full: bool = False, since_date: str | None = None, *, prospective: bool = False,
) -> dict:
    _ = self
    if since_date:
        from datetime import date

        return sync_config(config_id, full=full, since_date=date.fromisoformat(since_date))
    if prospective:
        return sync_config(config_id, prospective=True)
    return sync_config(config_id, full=full)


@celery_app.task(name="celery_tasks.tasks.iitk_tasks.run_iitk_date_sync_job_task", acks_late=True)
def run_iitk_date_sync_job_task(
    job_id: int, user_id: int | None = None, hospital_id: int | None = None,
) -> dict:
    from encounter_sets.source_sync import run_iitk_job

    return run_iitk_job(job_id, user_id=user_id)


@celery_app.task(
    name="celery_tasks.tasks.iitk_tasks.queue_active_iitk_syncs_task",
    bind=True,
    acks_late=True,
    max_retries=1,
)
def queue_active_iitk_syncs_task(self) -> dict:
    try:
        return queue_active_config_syncs()
    except Exception as exc:
        raise self.retry(exc=exc, countdown=5) from exc


@celery_app.task(name="celery_tasks.tasks.iitk_tasks.queue_iitk_daily_self_heal_task", bind=True, acks_late=True)
def queue_iitk_daily_self_heal_task(self) -> dict:
    """Re-list the last few days for every active IITK project (DB-backed beat)."""
    _ = self
    return queue_self_heal_syncs(days=SELF_HEAL_DAILY_DAYS, mode="self_heal_daily")


@celery_app.task(name="celery_tasks.tasks.iitk_tasks.queue_iitk_weekly_audit_task", bind=True, acks_late=True)
def queue_iitk_weekly_audit_task(self) -> dict:
    """Re-list a wider window weekly so late-uploaded sessions are not missed."""
    _ = self
    return queue_self_heal_syncs(days=SELF_HEAL_AUDIT_DAYS, mode="self_heal_weekly_audit")


@celery_app.task(
    name="celery_tasks.tasks.iitk_tasks.recover_stale_iitk_syncs_task",
    bind=True,
    acks_late=True,
)
def recover_stale_iitk_syncs_task(self) -> dict:
    _ = self
    return recover_stale_config_syncs()


@celery_app.task(
    name="celery_tasks.tasks.iitk_tasks.resync_incomplete_iitk_sessions_task",
    bind=True,
    acks_late=True,
)
def resync_incomplete_iitk_sessions_task(self, config_id: int) -> dict:
    """Re-fetch sessions whose images were uploaded after the session closed."""
    _ = self
    return resync_incomplete_sessions(config_id)


@celery_app.task(name="celery_tasks.tasks.iitk_tasks.repull_iitk_images_task", bind=True, acks_late=True)
def repull_iitk_images_task(
    self,
    limit_images: int = 50,
    before: str | None = None,
    batches: int = 1,
    dry_run: bool = False,
    user_id: int | None = None,
) -> dict:
    """Restore full-fidelity IITK images, newest first; see iitk_api_integration.image_repull.

    Chains itself (30 s apart) for ``batches`` batches so the provider is never hit in a burst.
    """
    from datetime import date

    from iitk_api_integration.image_repull import repull_batch

    _ = user_id
    summary = repull_batch(
        limit_images=limit_images,
        before=date.fromisoformat(before) if before else None,
        dry_run=dry_run,
    )
    result = summary.as_dict()
    if not dry_run and not summary.done and summary.next_before and batches > 1:
        self.apply_async(
            kwargs={"limit_images": limit_images, "before": summary.next_before, "batches": batches - 1},
            countdown=30,
        )
        result["next_batch_queued"] = True
    return result
