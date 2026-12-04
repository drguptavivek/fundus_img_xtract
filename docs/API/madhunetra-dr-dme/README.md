# MadhuNetrAI DR-DME Encounter APIs

The `dr_dme` workflow submits one completed EncounterSet as one synchronous MadhuNetrAI screening. Manual submissions require verification. It selects only JPEG/PNG macula-focused images with unambiguous laterality, permits at most 10 images per eye, and persists image-level DR and DME grades plus the complete provider output.

The local submission contract requires a stable MRN/UHID, integer patient age from 0 through 120, and sex (`male`, `female`, or `other`). Binocular patients require at least one macula image for OD and OS. A single-eye submission is accepted only when canonical patient metadata contains boolean `is_monocular=true`. EncounterSet Types supply these standard patient fields (`hospital_UHID`, `patient_age_yrs`, `sex`, and `is_monocular`); every Upload Profile selecting that type inherits the contract. The values are not tied to Remidio ingestion.

## Integration configuration

`GET /api/ai-models/madhunetra-dr-dme/integration` and `PATCH|POST /api/ai-models/madhunetra-dr-dme/integration` are restricted to `admin`. The GET response reports only whether a token exists. It never returns the token. JSON and form-encoded mutations are supported; unchecked form checkboxes disable the integration.

```json
{
  "api_base_url": "https://staging.example.org",
  "environment": "staging",
  "access_token": "replace-me",
  "is_enabled": true
}
```

The endpoint must be credential-free HTTPS. The access token is encrypted before database persistence. Omitting `access_token` preserves the existing token; an integration cannot be enabled without one. JSON mutations require `X-CSRFToken`.

## Project workflow

`GET /api/remote-inference/projects/{project_id}/encounter-workflows/dr-dme`

Returns `workflow_key`, `execution_scope`, provider/model capability, output targets, independent automatic/manual flags, automatic eligibility, and configuration blockers. Roles: `admin`, `local_admin`, or `data_manager`, scoped through the caller's assigned lab units.

`PATCH /api/remote-inference/projects/{project_id}/encounter-workflows/dr-dme`

JSON request:

```json
{
  "automatic_enabled": true,
  "manual_enabled": true,
  "automatic_eligibility": "always"
}
```

`automatic_eligibility` is `always` or `if_dr_ocr_report_present`. The latter requires completed server-side OCR with normalized `ocr.dr_report`; an upstream/PDF report alone is insufficient. Mutations require the normal session CSRF token (`X-CSRFToken` for JSON/HTMX).

In Project Settings, the manual control is presented under **Manual Remote AI Workflows** and the automatic control is presented as a DR + DME row under **Automated Remote AI Inference**. The two forms submit to this same project workflow API and preserve the other form's current value.

## Operator UI

Provider API requests identify the application with `User-Agent: FundusImageXtract/1.0`. During the Azure gateway migration, the default Python requests User-Agent returned gateway HTTP 403 while an otherwise identical request with this application User-Agent returned HTTP 200. This header applies to both presign and inference submission.

The active provider base URL is `https://api03.esanjeevani.in/prod/mno`; the client appends `/api/inference/presign/` and `/api/inference/`. The existing `Authorization: Token ...` scheme remains unchanged. Storage PUT requests forward every header from each presign upload's `headers` object, with `Content-Type` as a fallback. A refreshed presign response supplies the replacement upload headers after an expired URL. API credentials are not added to storage requests. A failed PUT aborts the encounter before inference submission; presign or ingest success alone does not prove image upload succeeded. Validate storage explicitly with a synthetic image: Azure Blob Storage should return HTTP 201 Created. Presign and upload testing does not require an inference submission.

The existing EncounterSet inference browser at `/uploads/encountersets/wadhwani_inference` has a workflow selector. `?workflow=dr_dme` shows only scoped projects with manual DR-DME enabled and defaults to fully eligible encounters. Its search supports eligibility (`eligible`, `any`, `not_verified`, or `binocular_one_eye` for non-monocular encounters with macula images from only one eye), capture-date range, camera, DR OCR report availability, inclusion of completed/in-progress DR/DME runs (failed runs remain visible for retry by default), and page sizes of 25, 50, 75, or 100 EncounterSets. Applied filters and pagination are persisted in the page URL and restored on reload or browser back/forward navigation; the Glaucoma inference browser follows the same URL-history behavior. Candidate cards show age, sex, canonical monocular status, report summary, eligibility blockers, and prior run/report state; macula images are grouped into side-by-side OD and OS columns with equal 150-pixel square thumbnails. The result header can select every visible, enabled encounter, while each card's accessible header checkbox controls that encounter without redundant label text. A header **View** button opens the matching project/month/date/encounter browser detail in a new tab. Selecting an EncounterSet still queues all its eligible macula images as one combined screening request; filters never split the encounter submission. The Glaucoma workflow exposes the equivalent select-all-visible and header **View** navigation for its image candidates.

The verification `is_not_gradable` image flag controls human grading eligibility only. It does not exclude an otherwise valid macula image from DR-DME WAI submission or from satisfying the required-eye check; WAI performs and persists its own image-quality assessment.

Candidate cards separately list every image marked ungradable during human verification. Human-ungradable macula images remain in the OD/OS WAI submission grid; non-macula images are shown only in the explanatory row. Select-all reports how many eligible visible encounters were selected, including an explicit message when a diagnostic filter contains no selectable encounters.

The DR/DME search contract and query composition live in the deep `remote_inference/dr_dme` feature package. The page and JSON API consume the same typed filter, candidate, image, and pagination contract.

Provider endpoint, environment, enablement, and token rotation are available on the linked DR/DME model's **Edit AI Model** page under **Admin → AI Models**. The provider settings are not global and are not shown on the AI Models list. The token field is always blank on render; leaving it blank retains the encrypted stored token. See the [WAI DR-DME AI Model User Guide](../../user-guide/wai-dr-dme-model-management.md).

Job and polling routes resolve the workflow from the persisted job type when `workflow=dr_dme` is absent. This keeps direct/bookmarked job URLs valid and prevents the shared status page from treating an encounter-scoped DR/DME job as a task-scoped Glaucoma job.

## Manual candidates

`GET /api/remote-inference/encounter-set-candidates?project_id=2&workflow=dr_dme&eligibility=eligible&capture_date_from=2026-08-01&capture_date_to=2026-08-19&camera_id=7&dr_report=present&include_prior=0&page=1&page_size=50`

Roles: `admin`, `local_admin`, `data_manager`, or `fileUploader`. Results are restricted to the caller's upload lab/project scope. `eligibility` defaults to `eligible`; invalid values also normalize to `eligible`. `dr_report` accepts `present`, `absent`, or an empty value for either. `include_prior` defaults to false: encounters without a run and encounters whose run failed remain visible; successful, partial, and in-progress runs are hidden unless this option is enabled. `page_size` is normalized to 25 unless it is 25, 50, 75, or 100. Each row includes EncounterSet UUID, capture date, lab, eligible macula-image DTOs, OD/OS counts, DR report summary, eligibility issues, run state, and provider report ID. The response also includes filtered encounter/image totals and pagination state. Diagnostic filters may return unverified or otherwise blocked encounters, but only fully eligible and verified candidates can be queued.

## Create a manual job

`POST /api/remote-inference/encounter-set-jobs`

```json
{
  "project_id": 2,
  "workflow": "dr_dme",
  "encounter_ids": [1201, 1202]
}
```

The request accepts 1–100 authorized, eligible EncounterSets and returns HTTP `202` with `job_token`. It creates one `JobItem` per encounter using `source_type=patient_encounter`; a task ID is intentionally absent because execution is encounter-scoped. Mutations require CSRF.

## Persistence and retries

The EncounterSet UUID is the provider `request_id` and is persisted before Presign. Retries and manual recovery reuse it; the unique encounter/model run prevents duplicate screenings. Before retrying a failed run, attempt-scoped Presign/Submit/error fields and stale image-result rows are cleared and rebuilt from the current eligible image selection. The durable run and request identity remain unchanged, and the earlier batch remains available as job history. Signed upload URLs and API tokens are never persisted. The provider report ID, sanitized Presign evidence, complete Submit response, remote keys, primary-image flags, laterality mismatch, similarity score, raw DR/DME values, mapped grades, and local `Grade` lineage are retained.

Completed DR and DME target results are also exposed in `/analytics/wai-api-statistics` alongside Glaucoma. Analytics rows and chips always include the disease name so identical positive/negative result types remain distinguishable.

The DR-DME batch status summary reports positive encounters and positive images from persisted mapped results. An image is positive when either its DR or DME result indicates disease; each encounter is counted once regardless of how many of its images are positive. Explicit no-disease and ungradable results are not counted as positive.

Provider upload failures are retried per image after 3 and 5 seconds. A 403 refreshes Presign with the same request ID and keys. Submit uses a 180-second timeout. Similarity scores of 80 or higher and image-level provider grading errors map both targets to the canonical ungradable grade while preserving raw evidence.

Common errors are returned as `400` validation failures, `403` authorization failures, `409` capability/eligibility conflicts, and `202` accepted jobs. Provider execution branches on the documented provider error code, not mutable detail text.

## Timeout and interrupted-batch cleanup

The submit client retains its 180-second per-request timeout, but all submit attempts and retry delays share a 240-second monotonic retry budget. Each retry receives only the remaining budget. Exhaustion reports `submit_timeout` and an unknown remote outcome; reuse the durable request ID when reconciling/retrying. HTTP timeouts are socket timeouts, not an absolute wall-clock deadline for a server continuously streaming data. Presign and image upload timeouts remain 30 and 60 seconds per attempt. Worker-wide soft/hard batch limits remain 3300/3600 seconds by default. On a soft timeout, the batch marks its unfinished items as failed and stops; successful items remain intact. A hard kill or worker loss is reconciled by the maintenance task described below.

The status DTO displays `stalled` after 15 minutes without job/item progress, with an explanation instead of indefinitely claiming active processing. This read is non-mutating. An active, long-running worker can still own a stalled batch; do not treat elapsed time alone as proof of abandonment.

Celery Beat queues `cleanup_abandoned_dr_dme_batches_task` every five minutes. The maintenance worker requires matching active/reserved/scheduled inspection responses and its own node response. Failed/incomplete inspection leaves jobs untouched. Only stale **processing** DR/DME jobs with no Celery owner are closed; queued-only broker jobs are not cancelled. Successful items and all inference-run/grade rows remain intact, including records shared with newer batches. Unfinished items become errors with `worker_interrupted`, and the job becomes `partial` when successes exist, otherwise `error`. A terminal-job guard prevents an old redelivered batch from resurrecting the closed job. Unknown upstream submissions still require reconciliation.

Operator scan (read-only, rolled back) from the repository:

```bash
docker compose exec -T celery-general-worker uv run python - < scripts/cleanup_stale_inference_jobs.py
```

Close one abandoned batch after reviewing the scan:

```bash
docker compose exec -T celery-general-worker uv run python - --token 0e9005a1736b40c7883e79d6e3caed9f --apply < scripts/cleanup_stale_inference_jobs.py
```

The script scans stale queued/processing database jobs of all types but closes only the explicitly selected DR/DME job after the same worker-ownership checks. It never revokes an active task or deletes clinical results. No new API endpoint is introduced. Activation requires coordinated web, general-worker and Beat restarts after active inference work has finished; no migration is needed.

For specifically reviewed queued glaucoma/export jobs, the operator script accepts repeated `--token` arguments plus `--include-queued`. This mode additionally reads Redis priority queues and unacknowledged delivery messages without consuming them, then repeats worker inspection to cover delivery transitions. Any matching token prevents closure. Without `--include-queued`, queued-only jobs remain protected. Applying still requires explicit tokens and supports only DR/DME batches, `wadhwani_glaucoma_inference`, and `project_export`; background cleanup remains DR/DME-only.
