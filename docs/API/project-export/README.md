# Project EncounterSet Export API

This API powers the **Project Export** tab at `/projects/<project_id>/export`.
It produces non-PII exports for EncounterSets in the caller's active project
and Lab Unit scope.

## Authorization and privacy

- Login is required.
- The caller must hold an active `data_manager` project grant, or be a system
  administrator.
- Project-scoped grants cover configured Lab Units in the project. Lab-scoped
  grants cover only their configured Lab Unit.
- The worker repeats authorization when the job runs. Revoked access stops the
  export.
- Patient names, source upload filenames, grader identity, and free-text
  grade comments are excluded. Images are renamed to `<image_uuid>.<ext>`.
- The `Encounters` sheet includes the sorted union of browser-visible patient
  and encounter metadata columns. Name, contact, address, date-of-birth, and
  filename-bearing fields are retained as columns with masked values; internal
  upload metadata is omitted.
  Opaque upstream fields containing `raw_metadata` are omitted entirely because
  their nested payloads may contain PII.
  MRN, patient ID, and `hospital_UHID` are retained as permitted non-PII
  linkage fields.

## Filters

- `date_from`: optional inclusive EncounterSet capture date, ISO `YYYY-MM-DD`.
- `date_to`: optional inclusive EncounterSet capture date, ISO `YYYY-MM-DD`.
- `grading_filter`:
  - `all`: all scoped EncounterSets;
  - `any_graded`: at least one saved Grade row on any encounter/image task;
  - `completed`: at least one task exists and every encounter/image task is
    in `final` state.
- Remidio / WAI AI result filters, each optional (default `all`). They
  combine with AND, and unknown values return `400`. Ungraded encounters are
  common, so pair them with `grading_filter=all`. Classification lives in
  `project_review/result_filters.py`; `GET .../exports/result-filters` lists
  every option.

  Remidio (Medios AI report from the Remidio API, `remidio_reports` type
  `mediosAIReport`, falling back to the OCR'd report text matched on its
  leading phrase when the encounter has no API result):

  | Parameter | Values |
  |---|---|
  | `remidio_dr` | `signs_detected` ("Signs of DR detected" / "Signs of DR or AMD detected"), `no_signs` |
  | `remidio_dr_warning` | `missing_images` (`inputSufficient=false`, API only), `poor_quality` (`qualitySufficient=false` or OCR "Images insufficient…"), `none` |
  | `remidio_amd` | `refer` (either type), `dr_or_amd` (DR and AMD refer), `amd_only` (AMD refer without DR), `no_signs` |
  | `remidio_amd_warning` | as `remidio_dr_warning`; the OCR warning must say "DR and AMD screening" |
  | `remidio_glaucoma` | `refer`, `signs_detected` (immediate or disc suspect), `immediate`, `disc_suspect`, `poor_quality`, `image_missing`, `no_refer` (from `gmaResult.patientLevelResult` or OCR text) |
  | `remidio_glaucoma_warning` | `missing_images`, `poor_quality`, `none` (OCR warning or the matching glaucoma result) |

  Remidio refers DR and AMD only when it detects signs. Quality and
  missing-image problems are warnings that can attach to any result. Glaucoma
  refers for signs, poor quality or a missing image.

  WAI (an encounter takes its worst image):

  | Parameter | Values |
  |---|---|
  | `wai_dr` | `any_dr`, `referable` (moderate NPDR or worse), `severe_or_pdr`, `pdr`, `severe_npdr`, `moderate_npdr`, `mild_dr`, `no_dr`, `not_gradable` (Madhunetra `dr` target) |
  | `wai_dme` | `dme_present`, `no_dme`, `not_gradable` (Madhunetra `dme` target) |
  | `wai_glaucoma` | `glaucoma`, `suspect`, `normal` (AI grades, `role_slot='ai'`, on glaucoma tasks) |

  An image export with any of these filters also writes `ai_results.csv`,
  beside the ZIPs and inside `1.zip`. It has one row per exported encounter:
  `encounter_uuid`, `capture_date`, each filter's category and label
  (`no_result` when that source has nothing), `image_count` and `image_files`.

Example: `GET /api/projects/3/exports/preview?grading_filter=all&remidio_amd=amd_only&remidio_amd_warning=none`

## `GET /api/projects/<project_id>/exports/result-filters`

Same authorization as the preview. Returns
`{"success": true, "data": [{"key", "source", "label", "options": [{"value", "label"}]}]}`
for every AI result filter. Unknown projects, or callers without export
authority, get `404`.

## `GET /api/projects/<project_id>/exports/preview`

Returns the matched EncounterSet, image, and task counts. It also returns
`image_export_limit: 250` and whether the filtered result can be exported with
images. The 250 limit counts EncounterSets, not images.

## `POST /api/projects/<project_id>/exports`

CSRF is required through `X-CSRFToken`.

JSON request:

```json
{
  "kind": "workbook",
  "date_from": "2026-09-01",
  "date_to": "2026-09-30",
  "grading_filter": "any_graded",
  "remidio_amd": "refer",
  "wai_dr": "referable"
}
```

`kind` is `workbook` or `images`. A successful request returns `202` with a
job token and status-page URL. An image request matching more than 250
EncounterSets returns `400` and must be narrowed; workbook exports have no
EncounterSet count limit.

The workbook contains `Encounters`, `Images`, `Tasks`, `Grade Submissions`,
and `Final Grades` sheets. Partial grading submissions remain present even if
the task has not reached `final`. `Final Grades` contains every task and marks
whether a persisted consensus/final grade exists, so unresolved tasks are not
silently omitted.

When the project has remote inference (Wadhwani AI) configured, the same
workbook also contains `WAI Encounter Results` (one row per encounter run:
model, status, errors, submitted image count and a DR/DME positive roll-up)
and `WAI Image Results` (one row per image and target: detected eye,
similarity, quality, raw label/score, mapped grade; single-image models such as
glaucoma appear with their AI grade: predicted class as `raw_label`, probability
as `raw_score`, grade as `mapped_grade`, plus run status and AI review status). They are built from the DuckDB package's `remote_ai`
stage (`project_export/stage_ai.py`), without an identifiers grant, so patient
ids and file names are scrubbed. Raw provider payloads and remote keys stay in
the DuckDB package only. Projects without remote inference get no WAI sheets.

The `Encounters` sheet includes the core `patient_id` plus MRN and hospital
UHID metadata when available. These stable project identifiers support joins
to other research datasets.

## `GET /api/projects/<project_id>/exports/recent`

Returns up to 10 recent project-export jobs created by the current user. Each
row includes status and status-page URL. Completed jobs also include artifact
names and authorized download URLs. Jobs created by other users are excluded.

The image export includes numbered ZIP files, native annotations,
multi-annotator JSONL, IITK `aiims-eom-v1` JSONL, COCO JSONL, and standard
COCO JSON. ZIP paths use
`EncounterSets/<encounter_uuid>/<image_uuid>.<ext>` with adjacent sidecars.

## `GET /api/projects/<project_id>/exports/<job_token>/<filename>`

Downloads a completed artifact. The request repeats project export authority,
requires the job to belong to the current user and project, and rejects unsafe
filenames. Invalid or unauthorized requests return `404`.

Saved export downloads revalidate the full lab scope recorded when the artifact was generated, in addition to job ownership, project and completion state. If scope was removed, or the legacy artifact has no authorization metadata, download returns 404 and the export must be regenerated. See [internal security review](../security/README.md).
