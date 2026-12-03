"""Read-only pending WAI list for classical direct image uploads."""
from dataclasses import dataclass, asdict
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import select, func, exists
from sqlalchemy.orm import selectinload

from authz.behaviors import clinical_rows
from services.uploads.access import upload_columns
from models import DirectImageUpload, Grade, GradingTask, LabUnit, Disease
from . import service


@dataclass(frozen=True)
class DirectCandidate:
    id: int
    uuid: str
    lab: str
    disease: str
    created_at: str
    verification_status: str


def list_pending(user_id, filters):
    with service.transaction_scope() as db:
        user = service.actor(db, user_id)
        model = service.integrations(db)['glaucoma']
        query = clinical_rows(db, select(DirectImageUpload).select_from(DirectImageUpload), user, upload_columns(DirectImageUpload)).where(
                DirectImageUpload.project_id.is_(None),
                exists(select(LabUnit.id).where(LabUnit.id == DirectImageUpload.lab_unit_id,
                    LabUnit.hospital_id == DirectImageUpload.hospital_id).correlate(DirectImageUpload)),
                DirectImageUpload.disease.has(Disease.name.ilike('glaucoma')),
            )
        # Direct uploads have no Remidio report or OD/OS fields. Do not invent
        # report presence or mark these images as having ambiguous clinical eyes.
        if (filters.report_status not in ('all', 'none') or filters.laterality == 'ambiguous'
                or filters.age_status == 'present' or 'present' in (filters.dr_report, filters.glaucoma_report, filters.wai_dr, filters.wai_glaucoma)):
            query = query.where(False)
        labs = tuple({'id': i, 'name': n} for i, n in db.execute(
            query.with_only_columns(LabUnit.id, LabUnit.name).join(LabUnit, LabUnit.id == DirectImageUpload.lab_unit_id).distinct().order_by(LabUnit.name)))
        diseases = tuple({'id': i, 'name': n} for i, n in db.execute(
            query.with_only_columns(Disease.id, Disease.name).join(Disease, Disease.id == DirectImageUpload.disease_id).distinct().order_by(Disease.name)))
        if model:
            completed = select(Grade.id).join(GradingTask, Grade.task_id == GradingTask.id).where(
                GradingTask.direct_image_upload_id == DirectImageUpload.id,
                Grade.ai_model_id == model.ai_model_id, Grade.role_slot == 'ai',
            ).correlate(DirectImageUpload).exists()
            query = query.where(~completed)
        if filters.lab_id:
            query = query.where(DirectImageUpload.lab_unit_id == filters.lab_id)
        if filters.disease_id:
            query = query.where(DirectImageUpload.disease_id == filters.disease_id)
        if filters.start:
            query = query.where(DirectImageUpload.created_at >= datetime.combine(filters.start, time.min, timezone.utc))
        if filters.end:
            query = query.where(DirectImageUpload.created_at < datetime.combine(filters.end + timedelta(days=1), time.min, timezone.utc))
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        uploads = db.scalars(query.options(selectinload(DirectImageUpload.lab_unit), selectinload(DirectImageUpload.disease),
            selectinload(DirectImageUpload.verifications)).order_by(DirectImageUpload.created_at, DirectImageUpload.id)
            .offset((filters.page - 1)*25).limit(25)).all()
        rows = [asdict(DirectCandidate(u.id, u.uuid, u.lab_unit.name, u.disease.name,
            u.created_at.isoformat(), u.verifications[0].verified_status if u.verifications else 'pending')) for u in uploads]
        return {'rows': rows, 'total': total, 'page': filters.page, 'page_size': 25, 'labs': labs, 'diseases': diseases}
