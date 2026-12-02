# Project Remote Inference API

Project remote inference has two independent project-owned controls in `/admin/upload-projects`:

- **Automated Remote AI Inference** decides whether and when ingestion events submit images automatically.
- **Manual Remote AI Workflows** decide whether authorized users may select a project's images and submit them manually.

Manual enablement belongs to the project. It does not depend on the Upload & Grading Profile that created an image and does not cause automatic inference.
Existing and new projects are disabled by default until an administrator explicitly enables a manual workflow.

Automated options are derived from active Upload Profiles assigned to the project. Direct Image requires that upload kind and disease in the profile. EncounterSet requires the upload kind plus an image-level grading scheme in an active EncounterSet configuration/package. Enabled Wadhwani models must be explicitly linked to the disease.

The current automated execution hooks are Direct Image and EncounterSet. Remidio API and Remidio ZIP profiles that ingest as EncounterSets are therefore configured through the EncounterSet row. Classical Remidio encounters and Pregraded uploads are not offered as automated options because those paths do not yet have a safe post-ingest Wadhwani execution hook.

## Read project automated workflows

`GET /api/remote-inference/projects/<project_id>/automated-workflows`

Each `automated_workflows` row includes disease/model IDs and names, `upload_kind`, `supporting_profiles`, `enabled`, `trigger_timing`, `encounter_eligibility`, and `image_selection`.

## Replace project automated workflows

`POST|PATCH /api/remote-inference/projects/<project_id>/automated-workflows`

Form requests use repeated `automated_remote_inference_workflow` values as `disease_id:ai_model_id:upload_kind`. EncounterSet option fields use `automated_remote_rule_<disease_id>_<ai_model_id>_<upload_kind>_encounter_eligibility` and `_image_selection`. The current ingestion hook uses `on_image_received`.

JSON requests use an `automated_remote_inference_workflows` array of objects with those six fields. Unsupported disease/upload paths are rejected. Submitting no rows deactivates the project's automated rules.

The old Upload Profile `ai_workflows` editor, reusable `/admin/remote-inference-policies` page, and their APIs were removed without redirects or runtime fallback. Migration `e9f0a1b2c3d4` copies effective project-policy rules that match current project profile capabilities. Follow-up migration `f0a1b2c3d4e5` permanently drops all four retired legacy configuration tables.

Manual migration checklist for old Upload Profile rows:

1. Open the affected project under Project Settings.
2. Confirm the expected disease/upload path appears and lists the intended supporting profile.
3. Enable the corresponding automated workflow and save.
4. For conditional EncounterSet behavior, confirm report eligibility and image selection match the previously intended behavior.

Legacy profile rows are not copied because they conflicted with the project policy source. In the current data, `GLAU_SCR_APP` Direct Image and `ICMR-VG` EncounterSet behavior were already represented by assigned project policies and were migrated from those effective assignments.

## Authentication and scope

- Authenticated browser session required.
- Configuration roles: `admin`, `local_admin`, or `data_manager`.
- CSRF is required for `POST` and `PATCH` using `csrf_token` or `X-CSRFToken`.
- Configuration requires at least one lab-unit assignment.
- Manual submission routes recheck both the project workflow and the caller's upload scope for the selected encounters.

## Read project manual workflows

`GET /api/remote-inference/projects/<project_id>/manual-workflows`

Response:

```json
{
  "success": true,
  "project_id": 3,
  "manual_workflows": [
    {
      "disease_id": 1,
      "disease_name": "Glaucoma",
      "ai_model_id": 1,
      "ai_model_name": "Wadhwani Glaucoma",
      "ai_model_version": "1.0",
      "provider": "wadhwani_glaucoma",
      "upload_kind": "encounter_set",
      "enabled": true
    }
  ]
}
```

## Replace project manual workflows

`POST|PATCH /api/remote-inference/projects/<project_id>/manual-workflows`

Form requests use repeated `manual_remote_inference_workflow` values. JSON requests use a `manual_remote_inference_workflows` array. Each value has the form `disease_id:ai_model_id:upload_kind`.

The current supported workflow is `<glaucoma_disease_id>:<wadhwani_ai_model_id>:encounter_set`.

Submitting no values disables every manual workflow for the project. Existing rows are deactivated rather than deleted so configuration history and reactivation remain possible.

```bash
curl -X POST "/api/remote-inference/projects/3/manual-workflows" \
  -H "X-CSRFToken: <token>" \
  -F "manual_remote_inference_workflow=1:1:encounter_set"
```

Success:

```json
{
  "success": true,
  "message": "Manual remote inference workflows updated.",
  "project_id": 3,
  "enabled_workflow_count": 1
}
```

Validation errors return HTTP `400`; missing projects return `404`; insufficient management scope returns `403`.

## Manual EncounterSet Wadhwani page

`GET /uploads/encountersets/wadhwani_inference`

The project selector includes active projects that have an active project-level Wadhwani Glaucoma `encounter_set` manual workflow and an EncounterSet in the caller's upload scope. The submission route repeats the project workflow check. Automated project rules do not grant manual submission permission.

## Resume an interrupted EncounterSet batch

`POST /api/remote-inference/wadhwani/encounter-set-jobs/<job_token>/resume`

Roles: `admin`, `local_admin`, or `data_manager`. CSRF is required. The caller must have access to every unfinished task's lab unit.

The endpoint accepts only a manual EncounterSet Wadhwani job that is still `processing` and whose processing item has been unchanged for at least five minutes. It:

1. preserves all successful job items and grades;
2. marks abandoned `running` inference records as failed with `worker_interrupted`;
3. resets only `processing` and `queued` items;
4. requeues those unfinished task IDs on the Wadhwani queue.

Concurrent or premature resume attempts return HTTP `409`. Missing jobs return `404`, scope failures return `403`, and a queue submission failure returns `503`.

```bash
curl -X POST "/api/remote-inference/wadhwani/encounter-set-jobs/<job_token>/resume" \
  -H "X-CSRFToken: <token>"
```

The browser status page exposes this operation as **Resume interrupted batch** only after the stale threshold has elapsed.

## List recent EncounterSet Wadhwani jobs

`GET /api/remote-inference/projects/<project_id>/wadhwani/encounter-set-jobs`

Roles: `admin`, `local_admin`, or `data_manager`. The response contains at most the latest 10 EncounterSet Wadhwani jobs for the project, restricted to the caller's accessible lab units. Each row contains the job token, timestamps, state counts, and `status_url`.

The endpoint returns JSON by default. An HTMX request with `HX-Request: true` returns the recent-jobs modal fragment used by `/uploads/encountersets/wadhwani_inference`.

## DR/DME provider HTTP diagnostics

The MadhuNetrAI client writes `madhunetrai_http` JSON events to the existing rotating
`/app/logs/wai.log` for every presign POST, storage PUT, and inference POST, including
retries. Each event has a client `trace_id`, encounter `request_id`, stage, attempt,
method and URL. Request events include headers, JSON and timeout; response events
include HTTP status, headers, body and elapsed milliseconds. Transport failures
include exception type and sanitized message. No extra provider requests are made.

API URLs retain their exact path. Signed upload URL query strings, authorization,
cookies, patient data and original filenames are redacted, including known patient
values echoed in error text. Image bodies are represented by byte count and SHA256,
never pixels. JSON error/detail fields and non-JSON error bodies are captured;
bodies/errors over 32,768 serialized characters have an explicit truncation marker.
Logs contain clinical output and storage keys: restrict access and review before
sharing with the provider. Existing `wai.log` rotation/retention still applies.

After deploying the client change, restart `celery-general-worker` with operator
approval before submitting an encounter. Follow its trace using its EncounterSet UUID:

```bash
docker compose exec -T web sh -c 'tail -F /app/logs/wai.log' | rg --line-buffered 'YOUR-ENCOUNTERSET-UUID'
```

Earlier completed attempts cannot be reconstructed from these new events. This is
internal logging only; the project REST API contract is unchanged.
