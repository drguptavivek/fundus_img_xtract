# Remidio API Integration

Admin/data-manager API for configuring Remidio accounts and pulling Remidio exam metadata into EyeImageManager.

Auth: Flask login session with role `admin` or `data_manager`.

CSRF: browser/session clients must send the standard `X-CSRFToken` header for `POST`/`PATCH` requests when CSRF protection is enabled.

Scope: Remidio `site` means a Remidio geographic/screening site. EyeImageManager `lab_unit` is the local operational unit. EyeImageManager anatomical site/area is not used for Remidio routing.

## Data Model

Local Remidio tables use integer primary keys.

- `remidio_connections`: encrypted Remidio account credentials and client headers.
- `remidio_sites`: sites returned by `getSites`; `site_custom_identifier` is manually configured because Remidio does not return it.
- `remidio_api_source_rules`: Remidio API source selectors keyed by `connection + site_custom_identifier + remidio_device_type`.
- `remidio_api_routing_profiles`: project-owned Remidio API routing profiles. One profile belongs to exactly one project.
- `project_upload_profile_remidio_api_bindings`: date-windowed bindings from one API source rule to one enabled project upload profile, lab unit, and camera.
- `remidio_routing_rules`: legacy direct Remidio API routing table retained for compatibility. It is not used by the new EncounterSet upload-profile workflow.
- `remidio_exams`: source exam metadata keyed by `connection + remidio_exam_id`.
- `remidio_images`: source image metadata keyed by local `remidio_exam_id + remidio_image_id`; once downloaded through the new workflow, `encounter_set_image_id` links to the local EncounterSet image row.
- `remidio_reports`: report/PDF/AI report metadata keyed by local `remidio_exam_id + remidio_report_id + report_type`; once downloaded through the new workflow, `encounter_set_attachment_id` links to the local non-task attachment row.
- `remidio_api_exam_encounters`: duplicate-safe association from one staged Remidio exam to one routed EncounterSet.

Remidio ZIP uploads remain separate. ZIP task defaults are configured on Upload & Grading Profiles with `default_disease_ids` and are not controlled by Remidio API source rules.

Remidio API imports use the saved `patient.patient_name` for the local encounter name whenever available. A generated `Remidio Patient <id>` name is used when the source omits the name. Metadata refreshes use the saved name if a later pull omits it.

## Scheduled intake and recovery

The database-backed `remidio-api-prospective-sync-minutely` schedule checks active projects every minute, around the clock. It re-lists today and yesterday, imports the newest pending exams first, and skips route/date work that is already queued or running. Each saved exam is offered immediately to the project's on-image-received glaucoma rules and automatic DR/DME workflow. The field encounter API reads the saved WAI results as soon as the inference worker persists them.

The separate `remidio-api-self-heal-daily` and `remidio-api-audit-weekly` schedules re-list the last 8 and 30 calendar days (including today) at 01:35 UTC daily and 02:05 UTC Sunday, respectively.

## MRN corrections

A live date-range or latest-patient pull, including scheduled project sync, reconciles a nonblank MRN with the existing encounter links for the same Remidio connection and exam ID. It updates the local MRN and the hospital UHID in patient metadata, where present. The existing encounter, images, reports, and grading associations are reused. Blank MRNs keep the last known value, and dry runs make no changes. To recover a historical correction, sync the exam's original date for its Remidio site.

Each changed encounter creates a `remidio_mrn_correction` entry under Admin → Sensitive Operations. Its details record the source, encounter ID, fields changed, old and new MRNs, and the previous JSON UHID.

In **Remidio API Sync → Historical Sync**, choose **Update metadata**, **Update files**, or **Update full** for an inclusive date range. The same actions are available on `POST /api/remidio/projects/{project_id}/sync` using the mode values in the [EncounterSet source sync contract](../encounter-source-sync/README.md). The existing project sync authorization and lab-unit scope apply. These actions check only exams already linked to the selected routes. Use `dry_run: true` to preview MRN changes or asset counts. Job details show the results per route and date.

## Endpoints

### List Connections

`GET /api/remidio/connections?project_id=1`

Response:

```json
{
  "success": true,
  "data": [
    {
      "id": 1,
      "name": "AIIMS Remidio",
      "project_id": 1,
      "base_url": "https://remidio-backend-india.appspot.com",
      "client_name": "PACS_GATEWAY",
      "active": true,
      "site_count": 3
    }
  ]
}
```

### Create Connection

`POST /api/remidio/connections`

```json
{
  "name": "AIIMS Remidio",
  "project_id": 1,
  "base_url": "https://remidio-backend-india.appspot.com",
  "client_name": "PACS_GATEWAY",
  "client_identification_token": "JWT_FROM_REMEDIO",
  "email": "user@example.org",
  "password": "secret"
}
```

Secrets are encrypted before storage and are never returned.

### Update Connection

`PATCH /api/remidio/connections/{connection_id}`

Accepts any create field plus `active`.

### Refresh Token

`POST /api/remidio/connections/{connection_id}/refresh-token`

Logs in with stored email/password, calls `getAuthToken`, and updates token timestamps. Tokens are not persisted or returned.

Gateway GET requests use bounded exponential-backoff recovery for authentication and transient upstream failures. A rejected/expired token clears both cached session tokens before retrying. HTTP 429 and 5xx responses are retried at most three times after the initial request, with delays of 1, 2, and 4 seconds; permanent failures remain visible in the project Remidio error log.

Successful project-sync creation responses include `data.status_url`, linking to the project Remidio Sync page where active jobs are refreshed every five seconds.

### Sync Sites

`POST /api/remidio/connections/{connection_id}/sync-sites`

Calls Remidio `GET /api/gateway/getSites` and upserts sites by `connection + remidio_site_id`.

### List Sites

`GET /api/remidio/connections/{connection_id}/sites`

### Configure Site Custom Identifier

`PATCH /api/remidio/sites/{site_id}`

```json
{
  "site_custom_identifier": "rpc_comoph_2",
  "active": true
}
```

The identifier must be copied manually from Remidio dashboard site settings.

### Legacy Routing Rules

These endpoints are retained for compatibility with the older direct Remidio API ingestion design. New Remidio API routed EncounterSet workflows should use API Source Rules plus API Bindings below.

`GET /api/remidio/routing-rules?connection_id=1&project_id=1`

`POST /api/remidio/routing-rules`

```json
{
  "remidio_connection_id": 1,
  "remidio_site_id": 2,
  "site_custom_identifier": "rpc_comoph_2",
  "remidio_device_type": "FOP",
  "project_id": 1,
  "lab_unit_id": 1,
  "camera_id": 2,
  "default_disease_id": null,
  "active": true
}
```

`remidio_device_type` is normalized to uppercase. Typical values from live testing are `FOP` and `PRISTINE`.

### List API Source Rules

`GET /api/remidio/api-source-rules?connection_id=1`

Response rows include active project/profile bindings for display:

```json
{
  "success": true,
  "data": [
    {
      "id": 4,
      "remidio_connection_id": 1,
      "connection_name": "r.pcenter",
      "site_custom_identifier": "rpc_comoph_2",
      "remidio_device_type": "PRISTINE",
      "active": true,
      "bindings": []
    }
  ]
}
```

### Create Or Update API Source Rule

`POST /api/remidio/api-source-rules`

```json
{
  "id": 4,
  "remidio_connection_id": 1,
  "remidio_site_id": 2,
  "site_custom_identifier": "rpc_comoph_2",
  "remidio_device_type": "PRISTINE",
  "active": true
}
```

An active source rule is unique by connection, site custom identifier, and device type.

### List API Bindings

`GET /api/remidio/api-bindings?project_upload_profile_id=7&source_rule_id=4`

### Create Or Update API Binding

`POST /api/remidio/api-bindings`

```json
{
  "project_upload_profile_id": 7,
  "remidio_api_source_rule_id": 4,
  "lab_unit_id": 2,
  "camera_id": 8,
  "active_from_date": "2026-04-01",
  "active_to_date": null,
  "active": true
}
```

Binding validation requires:

- the target project-profile mapping is active
- the Upload Profile is marked `automated_remidio_populated`
- the Upload Profile allows only `encounter_set`
- the Upload Profile includes the seeded `remidio_api_standard` EncounterSetType
- the Remidio EncounterSet mapping has image grading schemes and one default image grading scheme
- the lab unit is within the caller's management scope
- active date windows do not overlap for the same API source rule

### List API Routing Profiles

`GET /api/remidio/api-routing-profiles?project_id=1`

Returns project-owned routing profiles and their route rows. A routing profile is the user-facing rule set; existing source rules and bindings remain the underlying storage model. Each route row includes `routed_encounter_count`, the number of persisted `remidio_api_exam_encounters` linked to that exact binding. This is an EncounterSet count, not an image or grading-task count.

### Create Or Update API Routing Profile

`POST /api/remidio/api-routing-profiles`

```json
{
  "project_id": 1,
  "name": "SEVA Pristine API",
  "description": "PRISTINE device feed for SEVA Pristine",
  "active": true
}
```

One routing profile belongs to one project. Multiple routing profiles may target the same project.

Setting a routing profile to inactive also deactivates its active route rows. Open-ended route windows are closed at the current date so the inactive state is explicit in the route data. Inactive route rows remain as historical routing records and do not block a new active route for the same Remidio source/date window.

### List API Routing Rules

`GET /api/remidio/api-routing-rules?project_id=1`

Returns flattened route rows from active/inactive routing profiles.

### Create Or Update API Routing Rule

`POST /api/remidio/api-routing-rules`

```json
{
  "routing_profile_id": 2,
  "remidio_connection_id": 1,
  "remidio_site_id": 3,
  "site_custom_identifier": "rpc_comoph_2",
  "remidio_device_type": "PRISTINE",
  "project_upload_profile_id": 7,
  "lab_unit_id": 2,
  "camera_id": 8,
  "active_from_date": "2026-04-01",
  "active_to_date": null,
  "active": true,
  "remark": "Camera moved to OPD 3"
}
```

Validation:

- `remark` is optional free text of at most 100 characters (blank clears it; omitting the key keeps the stored remark); it is shown on the project summary page
- the routing profile must be active
- the target project upload profile must belong to the routing profile project
- the target upload profile must be automated Remidio API-populated, EncounterSet-only, and mapped to `remidio_api_standard`
- active date windows cannot overlap for the same `connection + site_custom_identifier + remidio_device_type`

### Activate Or Deactivate API Routing Rule

`POST /api/remidio/api-routing-rules/{route_id}/status`

```json
{
  "active": false
}
```

`PATCH` is also accepted. The caller must be in the route lab-unit management scope. Deactivating a route keeps the binding row for audit history, closes an open-ended route window at the current date, and frees the Remidio source/date window for another active route.

### Delete API Routing Rule

`DELETE /api/remidio/api-routing-rules/{route_id}`

Deletes a route only when no imported encounters reference the binding. If linked `remidio_api_exam_encounters` rows exist, the API deactivates the route instead and returns `data.result = "deactivated"` so historical encounter routing remains intact.

### Queue API Routing Profile Sync

`POST /api/remidio/api-routing-profiles/{routing_profile_id}/sync`

```json
{
  "start_date": "2026-04-01",
  "end_date": "2026-04-30",
  "limit": 20,
  "dry_run": false
}
```

Creates a `jobs` / `job_items` row and enqueues `celery_tasks.tasks.remidio_tasks.run_remidio_api_routing_profile_sync_task` on the maintenance queue. The worker fetches exams with `includeFilePaths=true`, then downloads and saves files through the selected routing profile before signed URLs expire.

### Pull Exams By Date

`POST /api/remidio/connections/{connection_id}/pull/exams-by-date`

```json
{
  "start_date": "2026-04-01",
  "end_date": "2026-04-30",
  "site_custom_identifier": "rpc_comoph_2",
  "dry_run": false
}
```

Calls Remidio `GET /api/gateway/getExamsByDate/{startDate}/{endDate}/{siteCustomIdentifier}?includeFilePaths=true`. Dates may be `YYYY-MM-DD` or `DD-MM-YYYY`; Remidio is called with `DD-MM-YYYY`. The `includeFilePaths=true` query parameter is required so Remidio returns one-hour signed HTTPS URLs in `path` and `thumbnailPath` fields for images and reports; without it, Remidio returns raw storage object keys that cannot be downloaded by this integration.

Response:

```json
{
  "success": true,
  "data": {
    "connection_id": 1,
    "dry_run": false,
    "start_date": "01-04-2026",
    "end_date": "30-04-2026",
    "site_custom_identifier": "rpc_comoph_2",
    "summary": {
      "exams_seen": 92,
      "exams_created": 92,
      "exams_updated": 0,
      "images_seen": 564,
      "images_created": 564,
      "images_updated": 0,
      "reports_seen": 26,
      "reports_created": 26,
      "reports_updated": 0
    }
  }
}
```

### Pull Latest Patient Exam

`POST /api/remidio/connections/{connection_id}/pull/latest-patient-exam`

```json
{
  "site_identifier": "5504695309172736",
  "mrn": "17136192",
  "dry_run": false
}
```

Calls Remidio `GET /api/gateway/getPatientWithLastExam/{siteIdentifier}/{mrn}`. Live testing showed this endpoint uses numeric Remidio `siteId`, not the manual `siteCustomIdentifier`.

### Ingest Staged Files

`POST /api/remidio/connections/{connection_id}/ingest/staged-files`

Downloads file bytes for staged Remidio rows and creates normal EyeImageManager rows:

- `PatientEncounters` for each Remidio exam.
- `EncounterSetImage` for each downloaded clinical image under `files/encounter_sets/YYYY_MM_DD/<encounter_id>/`.
- `EncounterSetAttachment` for each downloaded report/PDF under `files/encounter_sets/YYYY_MM_DD/<encounter_id>/attachments/`.
- `PatientEncounterTargetDisease` rows for image and encounter grading schemes configured on the routed Upload Profile.

The new workflow does not create grading tasks at Remidio API fetch time. Task creation remains a later verification/finalization step so documents, reports, discarded encounters, and non-gradable images do not leak into grading.

Request:

```json
{
  "site_custom_identifier": "rpc_comoph_2",
  "start_date": "2026-04-01",
  "end_date": "2026-04-30",
  "limit": 20,
  "pending_only": true,
  "include_images": true,
  "include_reports": true,
  "dry_run": false
}
```

Optional selectors:

- `remidio_exam_row_ids`: local `remidio_exams.id` values.
- `remidio_exam_ids`: external Remidio `examDetails.id` values.

Response:

```json
{
  "success": true,
  "data": {
    "connection_id": 1,
    "dry_run": false,
    "limit": 20,
    "summary": {
      "exams_seen": 2,
      "encounters_created": 2,
      "encounters_reused": 0,
      "images_seen": 8,
      "images_downloaded": 8,
      "images_skipped": 0,
      "reports_seen": 1,
      "reports_downloaded": 1,
      "reports_skipped": 0,
      "tasks_created": 0,
      "tasks_reused": 0,
      "route_errors": 0,
      "download_errors": 0
    }
  }
}
```

The downloader only fetches absolute signed `http(s)` links from Remidio `path`/`downloadUrl` fields. Date-range pulls request `includeFilePaths=true` before staging rows, and `getQueueItem` is expected to return signed URLs inline. If Remidio returns only a storage object key, the row is left staged with `download_error` instead of guessing an undocumented download endpoint.

## Validation

- Connection name must be unique.
- Connection secrets are required on create and encrypted at rest.
- `site_custom_identifier` is required for date-range pulls and routing rules.
- New Remidio API source rules are unique by active `connection + site_custom_identifier + remidio_device_type`.
- New Remidio API project/profile bindings cannot overlap by date for the same API source.
- `remidio_exam_id` is scoped by `remidio_connection_id`.
- `remidio_image_id` and `remidio_report_id` are scoped through the local Remidio exam row.
- Raw Remidio snapshots preserve source identity, clinical text, and signed/source URL fields for controlled DB storage. Credential-like fields such as auth tokens, passwords, and JWTs are still redacted.

## Current Limits

Queue acknowledgement is not implemented yet. `itemSuccessfullyHandled` should only be added after queue-item metadata and files are durably stored.

## Get Latest Patient Exam — verified behaviour

`GET /api/gateway/getPatientWithLastExam/{siteId}/{mrn}`

**This endpoint requires the numeric Remidio site id, not the site custom identifier**,
despite the vendor mail and the Postman path variable both naming it `siteCustomId`.
Confirmed against the live API twice, on 2026-04-30 and 2026-08-21:

| Value passed | Result |
| --- | --- |
| Site name (`AIIMS-Delhi`) | `500` |
| Site custom identifier (`comoph_4834`) | `404` |
| Numeric site id (`5733647311175680`) | `200`, exam returned |

`getExamsByDate` behaves the opposite way and requires the custom identifier, so the two
endpoints are not interchangeable in this respect.

The response body carries **no** site custom identifier, so
`pull_latest_patient_exam` resolves it locally from `RemidioSite` before staging. It
accepts either form and translates. Passing `None` through instead used to blank the
identifier on any exam a date pull had already staged — see
`_site_custom_identifier_for` and the guard in `persistence.py`.

### Per-patient re-fetch

`service.refetch_patient_for_project(db, project_id=..., mrn=..., site_custom_identifier=None)`
resolves the project's own routing profile to a connection and site, pulls that patient's
latest exam, and ingests it in one operation. Without an explicit site it tries every
site routed to the project, since a patient exists at only one and the endpoint returns
`404` for the others.

Exposed to field staff as `POST /api/mobile/v1/field/projects/{id}/patients/refetch`
(see `docs/API/mobile/field.md`). Prefer it over a window re-sync when a specific
patient's data looks wrong: one upstream call instead of a day's scan.
# Scheduled self-healing

Active Remidio-routed projects are reconciled automatically through the same
idempotent project-sync pipeline used by manual recovery. An hourly prospective
pull covers yesterday and today. A daily 01:35 UTC job re-pulls the inclusive
rolling eight-day window, and a Sunday 02:05 UTC audit re-pulls the inclusive
rolling 30-day window. Existing exams, images, reports, inference runs, and
grading tasks are reused; missing assets and downstream processing are queued.
Every run creates ordinary project-sync jobs and items, so results and persistent
route errors appear in the Remidio sync dashboard and error log.
