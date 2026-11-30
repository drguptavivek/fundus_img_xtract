"""Background EncounterSet verification, one transaction per encounter."""
from celery_app import celery_app
from encounter_sets.verification.jobs import process_job


@celery_app.task(name="celery_tasks.tasks.verification_tasks.run_verification_job", acks_late=True, reject_on_worker_lost=True)
def run_verification_job(token: str, *, user_id: int | None = None, hospital_id: int | None = None) -> None:
    process_job(token)
