# Project Remote Inference API

Project remote inference has two independent project-owned controls in `/admin/upload-projects`:

- **Automated Remote AI Inference** decides whether and when ingestion events submit images automatically.
- **Manual Remote AI Workflows** decide whether authorized users may select a project's images and submit them manually.

Manual enablement belongs to the project. It does not depend on the Upload & Grading Profile that created an image and does not cause automatic inference.
Existing and new projects are disabled by default until an administrator explicitly enables a manual workflow.

Automated options are derived from active Upload Profiles assigned to the project. Direct Image requires that upload kind and disease in the profile. EncounterSet requires the upload kind plus an image-level grading scheme in an active EncounterSet configuration/package. Enabled Wadhwani models must be explicitly linked to the disease.

The automated execution hooks are Direct Image and EncounterSet. Configure Remidio API, IITK API, and Remidio ZIP profiles that ingest as EncounterSets through the EncounterSet row. Classical Remidio encounters and Pregraded uploads do not currently have post-ingest Wadhwani hooks.

The database-backed `wai-inference-self-heal` schedule runs every 20 minutes on the `wadhwani` queue, alongside manual WAI work. It checks Celery workers and the Redis broker before resuming interrupted Wadhwani batches. Its backfill scans for EncounterSets with an image ingested in the past two days, including older exams imported recently and encounters awaiting verification, in projects with automatic inference configured. A checkpoint carries the scan forward when a run reaches 2,000 encounters.

Minute Remidio and IITK pulls use the dedicated `screening_intake` worker, which defaults to two slots (`CELERY_SCREENING_INTAKE_CONCURRENCY`). Inference submitted by those pulls uses the dedicated `screening_inference` worker, which defaults to one slot (`CELERY_SCREENING_INFERENCE_CONCURRENCY`). Start both dedicated workers with the new release before applying the schedule migrations. Intake and maintenance still honor the source sync locks for overlapping work on the same configuration.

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

Legacy unassigned ZIP encounters use the separate [manual legacy ZIP workflow](legacy-zips.md); project settings and automated ingestion behavior do not apply to that path.
