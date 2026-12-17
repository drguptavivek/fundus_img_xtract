"""One-time demographics fill for legacy ZIPs; no inference or verification changes."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import selectinload

from db_transaction_manager import transaction_scope
from models import PatientEncounters, PDF_DIR, DR_PDF_DIR, GLAUCOMA_PDF_DIR
from .demographics import Demographics, extract_pdf, fill_missing


@dataclass(frozen=True)
class Source:
    path: str
    s3_config_id: int | None = None
    s3_key: str | None = None


@dataclass(frozen=True)
class WorkItem:
    encounter_id: int
    sources: tuple[Source, ...]
    missing_fields: tuple[str, ...] = ("patient_age_yrs", "sex")


@dataclass(frozen=True)
class Inventory:
    items: tuple[WorkItem, ...]
    without_pdf: int


def worklist(limit=None):
    from remote_inference.dr_dme_service import _patient_value
    with transaction_scope() as db:
        encounters=db.query(PatientEncounters).options(
            selectinload(PatientEncounters.zip_file),
            selectinload(PatientEncounters.encounter_file_pdfs),
            selectinload(PatientEncounters.dr_reports),
            selectinload(PatientEncounters.glaucoma_reports),
        ).filter(PatientEncounters.zip_file_id.is_not(None),PatientEncounters.project_id.is_(None),PatientEncounters.is_set_based.is_(False)).order_by(PatientEncounters.id).all()
        items=[]
        without_pdf=0
        for e in encounters:
            age=_patient_value(e,'age','patient_age_yrs','age','patient_age','age_yrs')
            sex=_patient_value(e,'sex','sex','gender')
            if age not in (None,'') and sex not in (None,''):
                continue
            folder=e.zip_file.upload_date.strftime('%Y_%m_%d')
            sources=[]
            for pdf in sorted(e.encounter_file_pdfs,key=lambda r:r.id):
                if pdf.filename and Path(pdf.filename).name==pdf.filename:
                    sources.append(Source(str(PDF_DIR/folder/pdf.filename),pdf.s3_config_id,pdf.s3_object_key))
            for base,reports in ((DR_PDF_DIR,e.dr_reports),(GLAUCOMA_PDF_DIR,e.glaucoma_reports)):
                for report in reports:
                    name=report.report_file_name
                    if name and Path(name).name==name:
                        sources.append(Source(str(base/folder/name)))
            available=next((source for source in sources if Path(source.path).is_file()), None)
            if available is None:
                available=next((source for source in sources if source.s3_config_id and source.s3_key),None)
            if available is None:
                without_pdf+=1
                continue
            items.append(WorkItem(e.id,(available,),tuple(key for key,value in (('patient_age_yrs',age),('sex',sex)) if value in (None,''))))
            if limit and len(items)>=limit:
                break
        return Inventory(tuple(items),without_pdf)


def read_source(source):
    path=Path(source.path)
    if path.is_file():
        return path
    if source.s3_config_id and source.s3_key:
        from object_storage.client import full_object_key, get_s3_client
        from object_storage.resolver import resolve_read_config
        with transaction_scope() as db:
            config = resolve_read_config(db, source.s3_config_id)
            if config is None:
                return None
            client = get_s3_client(config)
            bucket = config.bucket_name
            full_key = full_object_key(config, source.s3_key)
        body = client.get_object(Bucket=bucket, Key=full_key)["Body"]
        try:
            data = body.read(25 * 1024 * 1024 + 1)
        finally:
            body.close()
        return data if len(data) <= 25 * 1024 * 1024 else None
    return None


def extract_item(item):
    """Read the chosen PDF until its missing fields are clear; record no sources."""
    if not item.sources:
        return Demographics()
    value=read_source(item.sources[0])
    return extract_pdf(value, required_fields=item.missing_fields) if value is not None else Demographics()


def apply_item(encounter_id, demographics):
    with transaction_scope() as db:
        encounter=db.query(PatientEncounters).filter(
            PatientEncounters.id==encounter_id,PatientEncounters.zip_file_id.is_not(None),
            PatientEncounters.project_id.is_(None),PatientEncounters.is_set_based.is_(False),
        ).with_for_update().first()
        if encounter is None:
            return ()
        return fill_missing(encounter,demographics)
