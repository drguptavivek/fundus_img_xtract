# process_pdfs.py
# This script processes PDF files in the 'files/pdfs' directory,
# It uses -      ocr_extraction.py   

import re
import os
from sqlalchemy.orm import Session as DBSession # Renamed to avoid conflict with `session` variable
from sqlalchemy import create_engine
import fitz # Import PyMuPDF for PDF splitting
from datetime import datetime, timezone
from pathlib import Path
import time

from utils.env_loader import load_environment
from utils.pii_masking import mask_patient_name, mask_patient_id

load_environment()

# Import database models and configurations
from models import (
    DR_PDF_DIR,
    ERROR_LOG,
    GLAUCOMA_PDF_DIR,
    PDF_DIR,
    SUCCESS_LOG,
    AMDReport,
    DiabeticRetinopathyReport,
    EncounterFile,
    EncounterFilePDF,
    GlaucomaReport,
    GlaucomaResultsCleaned,
    PatientEncounters,
    Session,
    ZipFile,
)



# --- Logs from .env ---


# Import the OCR extraction function from your separate file
# Make sure your OCR function is in 'ocr_extraction.py' in the same directory
# NOTE: Lazy import - imported inside functions to avoid loading OCR deps in web container


def clean_ocr_text(text: str | None) -> str | None:
    if not text:
        return text
    # Replace newlines with space, collapse multiple spaces
    return " ".join(text.split())


# Log files

def _sanitize_filename(filename: str) -> str:
    """Mask PII in filenames for logging."""
    if not filename:
        return ""
    # Expected format: {patient_id}_{patient_name}_{date}_{type}_Page{n}.pdf
    # Simple heuristic: mask everything between first underscore and date/type
    parts = filename.split('_')
    if len(parts) >= 3:
        # Assume parts[0] is ID, parts[1] is Name
        # We can rely on mask_patient_id for the first part if it looks like an ID
        masked_id = mask_patient_id(parts[0])
        masked_name = mask_patient_name(parts[1]) # Returns "Anonymous"
        
        # Reconstruct: MaskedID_Anonymous_Rest
        rest = "_".join(parts[2:])
        return f"{masked_id}_{masked_name}_{rest}"
    return filename

def log_success(filename: str, message: str = ""):
    safe_filename = _sanitize_filename(filename)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] SUCCESS {safe_filename}"
    if message:
        line += f" | {message}"
    with open(SUCCESS_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(f"LOG (success): {line}")

def log_error(filename: str, message: str):
    safe_filename = _sanitize_filename(filename)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] ERROR {safe_filename} | {message}"
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(f"LOG (error): {line}")


def get_daily_dirs(upload_date_str):
    """Get daily subdirectories for organizing files by the upload date from DB."""
    # Create dated directories using the upload date
    dr_pdf_daily = DR_PDF_DIR / upload_date_str
    glaucoma_pdf_daily = GLAUCOMA_PDF_DIR / upload_date_str
    
    return {
        'dr_pdf': dr_pdf_daily,
        'glaucoma_pdf': glaucoma_pdf_daily
    }


def process_pdf_for_ocr(
    db_session: DBSession,
    *,
    pdf_path: Path,
    patient_encounter: PatientEncounters,
    upload_date_str: str | None = None,
) -> dict:
    """Run OCR for one PDF and persist disease-specific canonical reports when absent."""
    upload_date_str = upload_date_str or datetime.now(timezone.utc).strftime("%Y_%m_%d")
    daily_dirs = get_daily_dirs(upload_date_str)
    daily_dirs["dr_pdf"].mkdir(parents=True, exist_ok=True)
    daily_dirs["glaucoma_pdf"].mkdir(parents=True, exist_ok=True)

    result = {
        "status": "completed",
        "source_pdf_filename": pdf_path.name,
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "dr_report": _empty_dr_ocr_result(),
        "amd_report": _empty_amd_ocr_result(),
        "glaucoma_report": _empty_glaucoma_ocr_result(),
    }

    from ocr_extraction import find_report_pages_by_coords_with_grid

    demographics = []
    ocr_result = find_report_pages_by_coords_with_grid(str(pdf_path), demographics_out=demographics)
    if demographics:
        from report_ocr.demographics import combine_readings, fill_missing
        combined = combine_readings(demographics)
        fill_missing(patient_encounter, combined)
        result["patient_demographics"] = combined.to_dict()
    if len(ocr_result) == 11:
        (
            pageNumberDiabeticReport,
            pageNumberAMDReport,
            pageNumberGlaucomaReport,
            text_diabetic_result,
            text_diabetic_qual_result,
            text_amd_result,
            text_amd_qual_result,
            text_glaucoma_result,
            vcdr_rt,
            vcdr_lt,
            text_gl_qual_result,
        ) = ocr_result
    elif len(ocr_result) == 10:
        (
            pageNumberDiabeticReport,
            pageNumberGlaucomaReport,
            text_diabetic_result,
            text_diabetic_qual_result,
            text_amd_result,
            text_amd_qual_result,
            text_glaucoma_result,
            vcdr_rt,
            vcdr_lt,
            text_gl_qual_result,
        ) = ocr_result
        pageNumberAMDReport = pageNumberDiabeticReport if text_amd_result or text_amd_qual_result else None
    elif len(ocr_result) == 8:
        (
            pageNumberDiabeticReport,
            pageNumberGlaucomaReport,
            text_diabetic_result,
            text_diabetic_qual_result,
            text_glaucoma_result,
            vcdr_rt,
            vcdr_lt,
            text_gl_qual_result,
        ) = ocr_result
        pageNumberAMDReport = None
        text_amd_result = text_amd_qual_result = None
    elif len(ocr_result) == 2:
        pageNumberDiabeticReport, pageNumberGlaucomaReport = ocr_result
        pageNumberAMDReport = None
        text_diabetic_result = text_diabetic_qual_result = None
        text_amd_result = text_amd_qual_result = None
        text_glaucoma_result = vcdr_rt = vcdr_lt = text_gl_qual_result = None
    else:
        raise ValueError(f"OCR function returned {len(ocr_result)} values, expected 2, 8, 10, or 11")

    pdf_document = None
    if pageNumberDiabeticReport is not None or pageNumberAMDReport is not None or pageNumberGlaucomaReport is not None:
        pdf_document = fitz.open(str(pdf_path))

    try:
        if pageNumberDiabeticReport is not None:
            result["dr_report"] = _process_detected_dr_report(
                db_session,
                pdf_document=pdf_document,
                pdf_path=pdf_path,
                patient_encounter=patient_encounter,
                daily_dir=daily_dirs["dr_pdf"],
                page_number=pageNumberDiabeticReport,
                text_result=text_diabetic_result,
                qualitative_result=text_diabetic_qual_result,
            )
        if pageNumberAMDReport is not None and (text_amd_result or text_amd_qual_result):
            amd_report_file_name = result["dr_report"].get("report_file_name")
            if pageNumberAMDReport != pageNumberDiabeticReport:
                amd_report_file_name = _save_split_report_pdf(
                    pdf_document,
                    page_number=pageNumberAMDReport,
                    target_dir=daily_dirs["dr_pdf"],
                    filename=_split_report_filename(patient_encounter, "DRAMD", pageNumberAMDReport),
                    source_name=pdf_path.name,
                )
            result["amd_report"] = _process_detected_amd_report(
                db_session,
                patient_encounter=patient_encounter,
                page_number=pageNumberAMDReport,
                text_result=text_amd_result,
                qualitative_result=text_amd_qual_result,
                report_file_name=amd_report_file_name,
            )

        if pageNumberGlaucomaReport is not None:
            result["glaucoma_report"] = _process_detected_glaucoma_report(
                db_session,
                pdf_document=pdf_document,
                pdf_path=pdf_path,
                patient_encounter=patient_encounter,
                daily_dir=daily_dirs["glaucoma_pdf"],
                page_number=pageNumberGlaucomaReport,
                text_result=text_glaucoma_result,
                vcdr_right=vcdr_rt,
                vcdr_left=vcdr_lt,
                qualitative_result=text_gl_qual_result,
            )
    finally:
        if pdf_document is not None:
            pdf_document.close()

    if not result["dr_report"]["detected"] and not result["amd_report"]["detected"] and not result["glaucoma_report"]["detected"]:
        result["status"] = "completed_no_reports_detected"
    return result


def _empty_dr_ocr_result() -> dict:
    return {
        "detected": False,
        "page": None,
        "dr_data": {},
        "diabetic_retinopathy_report_id": None,
        "promotion_status": "not_detected",
    }

def _empty_amd_ocr_result() -> dict:
    return {
        "detected": False,
        "page": None,
        "amd_data": {},
        "amd_report_id": None,
        "report_file_name": None,
        "promotion_status": "not_detected",
    }


def _empty_glaucoma_ocr_result() -> dict:
    return {
        "detected": False,
        "page": None,
        "glaucoma_data": {},
        "glaucoma_report_id": None,
        "glaucoma_results_cleaned_id": None,
        "promotion_status": "not_detected",
    }


def _process_detected_dr_report(
    db_session: DBSession,
    *,
    pdf_document,
    pdf_path: Path,
    patient_encounter: PatientEncounters,
    daily_dir: Path,
    page_number: int,
    text_result: str | None,
    qualitative_result: str | None,
) -> dict:
    dr_data = {
        "result": clean_ocr_text(text_result),
        "qualitative_result": clean_ocr_text(qualitative_result),
    }
    existing = (
        db_session.query(DiabeticRetinopathyReport)
        .filter_by(patient_encounter_id=patient_encounter.id)
        .order_by(DiabeticRetinopathyReport.id.asc())
        .first()
    )
    if existing is not None:
        return {
            "detected": True,
            "page": page_number,
            "dr_data": dr_data,
            "diabetic_retinopathy_report_id": existing.id,
            "report_file_name": existing.report_file_name,
            "promotion_status": "not_promoted_duplicate",
        }

    report_file_name = _save_split_report_pdf(
        pdf_document,
        page_number=page_number,
        target_dir=daily_dir,
        filename=_split_report_filename(patient_encounter, "DR", page_number),
        source_name=pdf_path.name,
    )
    row = DiabeticRetinopathyReport(
        patient_encounter_id=patient_encounter.id,
        result=dr_data["result"],
        qualitative_result=dr_data["qualitative_result"],
        report_file_name=report_file_name,
    )
    db_session.add(row)
    db_session.flush()
    return {
        "detected": True,
        "page": page_number,
        "dr_data": dr_data,
        "diabetic_retinopathy_report_id": row.id,
        "report_file_name": report_file_name,
        "promotion_status": "created_clinical_report",
    }


def _process_detected_amd_report(
    db_session: DBSession,
    *,
    patient_encounter: PatientEncounters,
    page_number: int,
    text_result: str | None,
    qualitative_result: str | None,
    report_file_name: str | None,
) -> dict:
    amd_data = {
        "result": clean_ocr_text(text_result),
        "qualitative_result": clean_ocr_text(qualitative_result),
    }
    existing = (
        db_session.query(AMDReport)
        .filter_by(patient_encounter_id=patient_encounter.id)
        .order_by(AMDReport.id.asc())
        .first()
    )
    if existing is not None:
        return {
            "detected": True,
            "page": page_number,
            "amd_data": amd_data,
            "amd_report_id": existing.id,
            "report_file_name": existing.report_file_name,
            "promotion_status": "not_promoted_duplicate",
        }

    row = AMDReport(
        patient_encounter_id=patient_encounter.id,
        result=amd_data["result"],
        qualitative_result=amd_data["qualitative_result"],
        report_file_name=report_file_name,
    )
    db_session.add(row)
    db_session.flush()
    return {
        "detected": True,
        "page": page_number,
        "amd_data": amd_data,
        "amd_report_id": row.id,
        "report_file_name": report_file_name,
        "promotion_status": "created_clinical_report",
    }


def _process_detected_glaucoma_report(
    db_session: DBSession,
    *,
    pdf_document,
    pdf_path: Path,
    patient_encounter: PatientEncounters,
    daily_dir: Path,
    page_number: int,
    text_result: str | None,
    vcdr_right: str | None,
    vcdr_left: str | None,
    qualitative_result: str | None,
) -> dict:
    glaucoma_data = {
        "vcdr_right": clean_ocr_text(vcdr_right),
        "vcdr_left": clean_ocr_text(vcdr_left),
        "result": clean_ocr_text(text_result),
        "qualitative_result": clean_ocr_text(qualitative_result),
    }
    existing = (
        db_session.query(GlaucomaReport)
        .filter_by(patient_encounter_id=patient_encounter.id)
        .order_by(GlaucomaReport.id.asc())
        .first()
    )
    if existing is not None:
        cleaned = (
            db_session.query(GlaucomaResultsCleaned)
            .filter_by(glaucoma_report_id=existing.id)
            .first()
        )
        return {
            "detected": True,
            "page": page_number,
            "glaucoma_data": glaucoma_data,
            "glaucoma_report_id": existing.id,
            "glaucoma_results_cleaned_id": cleaned.id if cleaned else None,
            "promotion_status": "not_promoted_duplicate",
        }

    report_file_name = _save_split_report_pdf(
        pdf_document,
        page_number=page_number,
        target_dir=daily_dir,
        filename=_split_report_filename(patient_encounter, "GL", page_number),
        source_name=pdf_path.name,
    )
    row = GlaucomaReport(
        patient_encounter_id=patient_encounter.id,
        vcdr_right=glaucoma_data["vcdr_right"],
        vcdr_left=glaucoma_data["vcdr_left"],
        result=glaucoma_data["result"],
        qualitative_result=glaucoma_data["qualitative_result"],
        report_file_name=report_file_name,
    )
    db_session.add(row)
    db_session.flush()
    cleaned = _upsert_glaucoma_results_cleaned(db_session, row)
    return {
        "detected": True,
        "page": page_number,
        "glaucoma_data": glaucoma_data,
        "glaucoma_report_id": row.id,
        "glaucoma_results_cleaned_id": cleaned.id,
        "promotion_status": "created_clinical_report",
    }


def _save_split_report_pdf(pdf_document, *, page_number: int, target_dir: Path, filename: str, source_name: str) -> str | None:
    if pdf_document is None:
        return None
    try:
        output_pdf = fitz.open()
        output_pdf.insert_pdf(pdf_document, from_page=page_number - 1, to_page=page_number - 1)
        target_path = target_dir / filename
        output_pdf.save(target_path)
        output_pdf.close()
        return filename
    except Exception as exc:  # noqa: BLE001
        log_error(source_name, f"Error saving split report page {page_number}: {exc}")
        return None


def _split_report_filename(patient_encounter: PatientEncounters, report_code: str, page_number: int) -> str:
    patient_id = patient_encounter.patient_id
    patient_name = (patient_encounter.name or "").replace(" ", "_")
    capture_date = patient_encounter.capture_date
    return f"{patient_id}_{patient_name}_{capture_date}_{report_code}_Page{page_number}.pdf"


def _upsert_glaucoma_results_cleaned(db_session: DBSession, report: GlaucomaReport) -> GlaucomaResultsCleaned:
    row = (
        db_session.query(GlaucomaResultsCleaned)
        .filter_by(glaucoma_report_id=report.id)
        .first()
    )
    if row is None:
        row = GlaucomaResultsCleaned(glaucoma_report_id=report.id, patient_encounter_id=report.patient_encounter_id)
        db_session.add(row)
    row.vcdr_right_num = _parse_first_float(report.vcdr_right)
    row.vcdr_left_num = _parse_first_float(report.vcdr_left)
    row.original_vcdr_right = report.vcdr_right
    row.original_vcdr_left = report.vcdr_left
    row.result = report.result
    row.qualitative_result = report.qualitative_result
    row.report_uuid = report.uuid
    row.report_file_name = report.report_file_name
    row.patient_encounter_id = report.patient_encounter_id
    db_session.flush()
    return row


def _parse_first_float(value: str | None) -> float | None:
    if not value:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)", str(value))
    if not match:
        return None
    try:
        number = float(match.group(1))
    except Exception:
        return None
    if 0.0 <= number <= 1.0:
        return number
    return None


# --- Main PDF Processing Logic ---

def process_all_pdfs_for_ocr(limit_filenames: set[str] | None = None):
    """
    Iterates through all PDF files in the PDF_DIR, performs OCR,
    stores the extracted results into the database, and
    splits and saves individual report pages to new directories.
    """
    print("Starting PDF OCR processing workflow...")
    db_session: DBSession = Session() # Create a session instance

    try:
        # Build a targeted worklist from DB: only unprocessed EncounterFilePDFs
        rows = (
            db_session.query(EncounterFilePDF, PatientEncounters, ZipFile)
            .join(PatientEncounters, EncounterFilePDF.patient_encounter_id == PatientEncounters.id)
            .join(ZipFile, PatientEncounters.zip_file_id == ZipFile.id)
            .filter((EncounterFilePDF.ocr_processed == False) | (EncounterFilePDF.ocr_processed.is_(None)))
            .all()
        )

        if not rows:
            print("\nNo unprocessed PDFs found (EncounterFilePDF.ocr_processed==False). Nothing to do.")
            return

        work_items: list[tuple[Path, PatientEncounters, str, ZipFile]] = []  # (pdf_path, encounter, filename, zip_file)
        for ef, enc, zip_file in rows:
            # Get the upload date from the zip file record and format as yyyy_mm_dd
            upload_date = zip_file.upload_date
            upload_date_str = upload_date.strftime("%Y_%m_%d") if upload_date else datetime.now().strftime("%Y_%m_%d")
            
            # Construct PDF path with date subdirectory: PDF_DIR/yyyy_mm_dd/filename
            pdf_path = PDF_DIR / upload_date_str / (ef.filename or "")
            if not ef.filename:
                continue
            if limit_filenames is not None and ef.filename not in limit_filenames:
                continue
            if not pdf_path.exists():
                log_error(ef.filename, "PDF file missing on disk; skipping")
                continue
            work_items.append((pdf_path, enc, ef.filename, zip_file))

        total_files = len(work_items)
        for idx, (pdf_path, patient_encounter, ef_filename, zip_file) in enumerate(work_items, start=1):
            print(f"\n--- Processing file {idx}/{total_files}: '{pdf_path.name}' ---")

            # Get the upload date from the zip file record
            upload_date = zip_file.upload_date
            # Format the date as YYYY_MM_DD string for directory naming
            upload_date_str = upload_date.strftime("%Y_%m_%d") if upload_date else datetime.now().strftime("%Y_%m_%d")
            
            # Get daily directories based on the upload date
            daily_dirs = get_daily_dirs(upload_date_str)
            
            # Ensure new split PDF directories exist
            daily_dirs['dr_pdf'].mkdir(parents=True, exist_ok=True)
            daily_dirs['glaucoma_pdf'].mkdir(parents=True, exist_ok=True)
            print(f"Created directories: {daily_dirs['dr_pdf']} and {daily_dirs['glaucoma_pdf']}")

            # Use data from DB for consistent naming
            extracted_patient_id = patient_encounter.patient_id
            patient_name_for_filename = (patient_encounter.name or '').replace(' ', '_')
            capture_date_for_filename = patient_encounter.capture_date

            # Skip if reports already exist for this encounter
            already_dr = db_session.query(DiabeticRetinopathyReport).filter_by(patient_encounter_id=patient_encounter.id).first()
            already_gl = db_session.query(GlaucomaReport).filter_by(patient_encounter_id=patient_encounter.id).first()
            if already_dr or already_gl:
                log_error(pdf_path.name, f"Reports for patient ID  {extracted_patient_id}  already exist. Skipping OCR")
                # Optionally mark as processed to avoid repeated attempts
                enc_file = db_session.query(EncounterFilePDF).filter_by(patient_encounter_id=patient_encounter.id, filename=pdf_path.name).first()
                if enc_file and not enc_file.ocr_processed:
                    enc_file.ocr_processed = True
                    db_session.add(enc_file)
                    db_session.commit()
                continue

            # Check if this PDF has already been OCR processed for reports
            # We can check if any DR or Glaucoma reports already exist for this encounter
            # Fill age/sex independently of already-created disease report rows.
            from report_ocr.demographics import extract_pdf, fill_missing
            try:
                fill_missing(patient_encounter, extract_pdf(pdf_path))
                db_session.commit()
            except Exception:
                db_session.rollback()

            existing_dr_report = db_session.query(DiabeticRetinopathyReport).filter_by(patient_encounter_id=patient_encounter.id).first()
            existing_gl_report = db_session.query(GlaucomaReport).filter_by(patient_encounter_id=patient_encounter.id).first()

            if existing_dr_report or existing_gl_report:
                print(f"Reports for patient ID '{extracted_patient_id}' from '{pdf_path.name}' already exist. Skipping OCR.")
                log_error(pdf_path.name, f"Reports for patient ID  {extracted_patient_id}  already exist. Skipping OCR")
                
                # Optionally, update the EncounterFilePDF's ocr_processed flag if not already set
                encounter_file = db_session.query(EncounterFilePDF).filter_by(
                    patient_encounter_id=patient_encounter.id, filename=pdf_path.name
                ).first()
                if encounter_file and not encounter_file.ocr_processed:
                    encounter_file.ocr_processed = True
                    db_session.add(encounter_file)
                    db_session.commit()
                    print(f"Updated ocr_processed flag for '{pdf_path.name}'.")
                continue


            # Perform OCR extraction
            # Lazy import to avoid loading OCR deps in web container
            from ocr_extraction import find_report_pages_by_coords_with_grid
            ocr_result = find_report_pages_by_coords_with_grid(str(pdf_path)) # find_report_pages_by_coords_with_grid expects string path
            
            # Handle different return formats from OCR function
            if len(ocr_result) == 11:
                # Current result with DR page, AMD page, glaucoma page, and extracted text.
                (pageNumberDiabeticReport, _pageNumberAMDReport, pageNumberGlaucomaReport,
                 text_diabetic_result, text_diabetic_qual_result,
                 _text_amd_result, _text_amd_qual_result,
                 text_glaucoma_result, vcdr_rt, vcdr_lt, text_gl_qual_result) = ocr_result
            elif len(ocr_result) == 10:
                # Previous DR+AMD result shape used the DR page as the AMD source page.
                (pageNumberDiabeticReport, pageNumberGlaucomaReport,
                 text_diabetic_result, text_diabetic_qual_result,
                 _text_amd_result, _text_amd_qual_result,
                 text_glaucoma_result, vcdr_rt, vcdr_lt, text_gl_qual_result) = ocr_result
            elif len(ocr_result) == 8:
                # Full result with all 8 values
                (pageNumberDiabeticReport, pageNumberGlaucomaReport,
                 text_diabetic_result, text_diabetic_qual_result,
                 text_glaucoma_result, vcdr_rt, vcdr_lt, text_gl_qual_result) = ocr_result
            elif len(ocr_result) == 2:
                # Minimal result with just page numbers
                pageNumberDiabeticReport, pageNumberGlaucomaReport = ocr_result
                text_diabetic_result = text_diabetic_qual_result = None
                text_glaucoma_result = vcdr_rt = vcdr_lt = text_gl_qual_result = None
            else:
                # Unexpected result format
                raise ValueError(f"OCR function returned {len(ocr_result)} values, expected 2, 8, 10, or 11")

            # Open the PDF for splitting if any report page is found
            pdf_document = None
            if pageNumberDiabeticReport is not None or pageNumberGlaucomaReport is not None:
                try:
                    pdf_document = fitz.open(str(pdf_path))
                except Exception as e:
                    msg = f"Error opening PDF for splitting: {e}"
                    print(f"Error opening PDF for splitting '{pdf_path.name}': {e}")
                    log_error(pdf_path.name, msg)
                    pdf_document = None  # Ensure it's None if opening failed

            # Initialize filenames for split PDFs
            dr_pdf_filename = None
            gl_pdf_filename = None

            # Process and store Diabetic Retinopathy Report if found
            if pageNumberDiabeticReport is not None:
                if pdf_document:
                    try:
                        # Pages are 0-indexed in PyMuPDF, so subtract 1 from pageNumberDiabeticReport
                        output_dr_pdf = fitz.open() # Create new PDF
                        output_dr_pdf.insert_pdf(pdf_document, from_page=pageNumberDiabeticReport - 1, to_page=pageNumberDiabeticReport - 1)
                        
                        dr_pdf_filename = f"{extracted_patient_id}_{patient_name_for_filename}_{capture_date_for_filename}_DR_Page{pageNumberDiabeticReport}.pdf"
                        dr_pdf_path = daily_dirs['dr_pdf'] / dr_pdf_filename
                        output_dr_pdf.save(dr_pdf_path)
                        output_dr_pdf.close()
                        print(f"  Saved DR report page {pageNumberDiabeticReport} to '{dr_pdf_path.name}'.")
                    except Exception as e:
                        err = f"Error saving DR report page {pageNumberDiabeticReport}: {e}"
                        print(f"  {err} for '{pdf_path.name}'")
                        log_error(pdf_path.name, err)

                new_dr_report = DiabeticRetinopathyReport(
                    patient_encounter_id=patient_encounter.id,
                    result=clean_ocr_text(text_diabetic_result), # Directly use OCR output
                    qualitative_result=clean_ocr_text(text_diabetic_qual_result), # Store qualitative result
                    report_file_name=dr_pdf_filename # Store the name of the split DR PDF
                )
                db_session.add(new_dr_report)
                db_session.flush()
                if dr_pdf_filename:
                    from object_storage.sync_service import enqueue_sync

                    enqueue_sync(db_session, new_dr_report, "original")
                print(f"  Added Diabetic Retinopathy Report for {patient_encounter.name}.")

            # Process and store Glaucoma Report if found
            if pageNumberGlaucomaReport is not None:
                if pdf_document:
                    try:
                        # Pages are 0-indexed in PyMuPDF, so subtract 1 from pageNumberGlaucomaReport
                        output_gl_pdf = fitz.open() # Create new PDF
                        output_gl_pdf.insert_pdf(pdf_document, from_page=pageNumberGlaucomaReport - 1, to_page=pageNumberGlaucomaReport - 1)
                        
                        gl_pdf_filename = f"{extracted_patient_id}_{patient_name_for_filename}_{capture_date_for_filename}_GL_Page{pageNumberGlaucomaReport}.pdf"
                        gl_pdf_path = daily_dirs['glaucoma_pdf'] / gl_pdf_filename
                        output_gl_pdf.save(gl_pdf_path)
                        output_gl_pdf.close()
                        print(f"  Saved Glaucoma report page {pageNumberGlaucomaReport} to '{gl_pdf_path.name}'.")
                    except Exception as e:
                        err = f"Error saving Glaucoma report page {pageNumberGlaucomaReport}: {e}"
                        print(f"  {err} for '{pdf_path.name}'")
                        log_error(pdf_path.name, err)

                new_glaucoma_report = GlaucomaReport(
                    patient_encounter_id=patient_encounter.id,
                    vcdr_right=clean_ocr_text(vcdr_rt), # Directly use string OCR output
                    vcdr_left=clean_ocr_text(vcdr_lt),  # Directly use string OCR output
                    result=clean_ocr_text(text_glaucoma_result), # Directly use OCR output
                    qualitative_result=clean_ocr_text(text_gl_qual_result), # Store qualitative result
                    report_file_name=gl_pdf_filename # Store the name of the split Glaucoma PDF
                )
                db_session.add(new_glaucoma_report)
                db_session.flush()
                if gl_pdf_filename:
                    from object_storage.sync_service import enqueue_sync

                    enqueue_sync(db_session, new_glaucoma_report, "original")
                print(f"  Added Glaucoma Report for {patient_encounter.name}.")
                if vcdr_rt is not None:
                    print(f"    VCDR Right: {vcdr_rt}")
                if vcdr_lt is not None:
                    print(f"    VCDR Left: {vcdr_lt}")
            
            # Close the original PDF document after processing all relevant pages
            if pdf_document:
                pdf_document.close()

            # Update the ocr_processed flag for the specific PDF file
            # This is important to know which files have had their OCR extracted and stored
            encounter_file = db_session.query(EncounterFilePDF).filter_by(
                patient_encounter_id=patient_encounter.id, filename=pdf_path.name
            ).first()

            if encounter_file:
                encounter_file.ocr_processed = True
                db_session.add(encounter_file)
                msg = f"Marked '{pdf_path.name}' as OCR processed in EncounterFilePDF."
                print(f"  {msg}")
                log_success(pdf_path.name, msg)
                
            else:
                warn = f"Could not find EncounterFilePDF entry for '{pdf_path.name}'."
                print(f"  Warning: {warn}")
                log_error(pdf_path.name, warn)

            db_session.commit() # Commit changes for the current PDF

            print(f"Successfully processed OCR and split pages for '{pdf_path.name}'.")
            log_success(pdf_path.name, "OCR and split pages completed")
            # Brief pause between PDFs to smooth IO/CPU
            time.sleep(1)

    except Exception as e:
        # Capture whichever file was in scope, else mark as UNKNOWN
        file_name = pdf_path.name if 'pdf_path' in locals() and pdf_path else "UNKNOWN"
        msg = f"An error occurred during PDF OCR processing: {e}"
        print(msg)
        db_session.rollback()  # Roll back all changes in case of an error
        log_error(file_name, msg)

    finally:
        db_session.close() # Always close the session
        msg = "PDF OCR processing workflow finished."
        print("\n" + msg)
        log_success("(workflow)", msg)

if __name__ == '__main__':
    process_all_pdfs_for_ocr()
