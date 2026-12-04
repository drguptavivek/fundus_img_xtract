# Remidio EncounterSet Attachment OCR API

The EncounterSet verification and browser workspaces use this API to queue PDF OCR and poll its status without navigating away from the page.

## Queue or rerun OCR

`POST /api/remidio/encounter-set-attachments/{attachment_id}/ocr`

JSON request:

```json
{"force": true}
```

`force` requests a rerun even when prior OCR metadata exists. Browser requests require `X-CSRFToken`. Allowed roles are `admin`, `local_admin`, `data_manager`, `fileUploader`, and `optometrist`; attachment access is additionally restricted by upload scope.

## Read OCR status

`GET /api/remidio/encounter-set-attachments/{attachment_id}/ocr`

The response `data` includes `status`, queue/start/completion/failure timestamps, `error`, and any structured `dr_report`, `amd_report`, and `glaucoma_report`. Active states are `queued` and `processing`; terminal states are `completed`, `completed_no_reports_detected`, and `failed`.

The verification UI polls this endpoint while its OCR progress modal is open. Closing the modal after a terminal state reloads the document panel from the server so the latest report fields are displayed.

## Recover project reports with missing Referral

`GET /api/remidio/projects/{project_id}/encounter-set-attachment-ocr/pending` returns scoped project OCR counts. `POST` to the same endpoint queues pending Remidio AI-report PDFs and returns `newly_queued_count` and `queued_attachment_ids` alongside those counts. It uses the same roles and upload scope as attachment OCR; POST requires `X-CSRFToken` and accepts an empty JSON object. Active queued/processing attachments are not queued again.

Completed reports for unverified encounters with missing Referral Yes/No or Referral Yes without positive diseases count as pending recovery. POST first derives referral status and project-supported positive diseases from saved attachment findings; if Referral remains missing or positive without diseases, it queues PDF OCR again. In particular, general referral-positive flags with only a negative glaucoma result and missing DR/AMD extraction trigger an OCR rerun rather than being treated as recovered. Verified/excluded encounters are not selected for this additional recovery. A completed OCR attempt with no usable result can still require manual referral selection. After recovery completes, retry verification. These endpoints return JSON only, with no HTMX fragments.

### Patient demographics

Report OCR may additionally return `patient_demographics` with clear
`patient_age_yrs` and/or normalized `sex`. It fills only missing encounter metadata
using those canonical keys. Existing values are preserved; uncertain reads are
omitted without review flags or new source PDF/page metadata. This does not change
verification or trigger inference. For old ZIP reports, use the operator-run
[one-time backfill](../../10-DEVELOP/legacy-zip-demographics.md).
