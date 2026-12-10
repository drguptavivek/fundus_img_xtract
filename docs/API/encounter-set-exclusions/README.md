# Encounter Set Exclusions API

Exclude a whole EncounterSet from the live system at **any grading stage** (pending, resident done,
resident2 done, arbitration, final), for example when one set turns out to contain images from several
different people. Exclusion is reversible.

Domain module: `encounter_sets/exclusion/` (service, archive engine, file mover, models).
Pages: `/verify_encounter_set/exclusions` (list + restore) and
`/verify_encounter_set/exclusions/new/<encounter_uuid>` (confirm with reason). The encounter viewer shows an
**Exclude encounter set** action to users allowed to use it.

## What exclusion does

1. Finds every row that depends on the encounter by walking PostgreSQL foreign keys from
   `patient_encounters` (images, attachments, packages, scopes, tasks, grades, consensus, annotations,
   submission items, AI results, Remidio/IITK link rows, verification history, ...). New tables that
   reference any of these are picked up automatically.
2. Invalidates active grading workbench sessions on its tasks/packages (`close_reason = encounter_excluded`).
3. Copies each row verbatim (`to_jsonb`) into `encounter_exclusion_rows`, then deletes the rows,
   children first.
4. Rows outside the tree that only *point at* it through a `SET NULL` key (Remidio exams/images/reports,
   workbench sessions, submission events) are kept; their link value is recorded for restore.
5. Moves the encounter's file folder (`files/encounter_sets/<date>/<encounter_id>`) to
   `files/excluded_encounters/<exclusion_uuid>/...`.
6. Tombstones the source records (`remidio_exam:<remidio_exams.id>`, `iitk_session:<config_id>:<session_id>`)
   so the Remidio and IITK importers skip them and do not re-create the encounter.

Grading queues, dashboards and exports stop seeing the encounter immediately. Materialized views drop it on
their next scheduled refresh; no view definition changes.

Negative-control bookkeeping on other packages is left unchanged.

Restore re-inserts the archived rows with their original ids (parents first), reconnects recorded links,
removes the tombstones and moves the files back. Grading resumes from the state it was in.

## Authorization

Login required. CSRF required on POST (`X-CSRFToken` header or form `csrf_token`).
Allowed when the user, within the encounter's scope, has one of:

- global `admin`
- `data_manager` on the encounter's assigned lab unit
- project role `project_pi`, `project_admin` or `data_manager` on the encounter's project/lab unit

Out-of-scope encounters and exclusions return `404`.

## Endpoints

### `GET /api/encounter-sets/<encounter_uuid>/exclusion-preview`

What would move, without changing anything.

```json
{"success": true, "preview": {
  "encounter_id": 3447, "encounter_uuid": "466b...", "project_id": 3, "lab_unit_id": 1,
  "verified_status": "verified", "image_count": 53,
  "task_states": {"resident2_done": 54},
  "row_counts": {"grades": 161, "grading_tasks": 54, "encounter_set_images": 53, "patient_encounters": 1},
  "source_refs": ["remidio_exam:2353"]
}}
```

### `POST /api/encounter-sets/<encounter_uuid>/exclusion`

Body (JSON or form): `{"reason": "Images from several patients under one test record"}`.
`reason` is required (max 2000 characters).

- `201` `{"success": true, "exclusion": {...}, "redirect_url": "/verify_encounter_set/exclusions?highlight=<uuid>"}`.
  HTMX requests (`HX-Request: true`) also get an `HX-Redirect` header to the exclusions page.
- `400` `{"success": false, "error": "validation_error", "message": "..."}`: missing reason, or not an EncounterSet.
- `404` `{"error": "not_found"}`: unknown or out of scope.

### `GET /api/encounter-set-exclusions?status=excluded|restored&limit=200`

Lists exclusions in the caller's scope, newest first (`limit` max 500).

### `GET /api/encounter-set-exclusions/<exclusion_uuid>`

One exclusion.

### `POST /api/encounter-set-exclusions/<exclusion_uuid>/restore`

- `200` with the restored exclusion (HTMX: `HX-Redirect`).
- `409` `{"error": "conflict"}`: already restored, or the original encounter id is in use again.

### Exclusion DTO

```json
{"uuid": "...", "status": "excluded", "original_encounter_id": 3447, "original_encounter_uuid": "...",
 "project_id": 3, "lab_unit_id": 1, "reason": "...",
 "excluded_by": "username", "excluded_at": "2026-12-10T12:00:00+00:00",
 "restored_by": null, "restored_at": null,
 "row_counts": {"grades": 161, "...": 0}, "files_moved": 1}
```

## Example

```bash
curl -X POST https://<host>/api/encounter-sets/<encounter_uuid>/exclusion \
  -H "X-CSRFToken: <token>" -H "Content-Type: application/json" \
  -b cookies.txt -d '{"reason": "Mixed patients in one set"}'
```

## Tables

- `encounter_exclusions`: one row per exclusion (status, reason, who/when, row counts, file moves).
- `encounter_exclusion_rows`: archived rows (`action = deleted`) and recorded links (`action = nulled`).
- `encounter_exclusion_tombstones`: source records blocked from re-import while excluded.

The downgrade migration refuses to drop these tables while any encounter is still excluded, because the
archive is the only copy.

## Grader exclusion requests

Graders cannot exclude anything themselves, and they only ever see their grading set (package), never the
EncounterSet behind it. From the grading workbench they can **Request exclusion** with a reason:

- The request is stored in `encounter_exclusion_requests` (status `pending`, `approved`, `declined`).
- The grader's workbench session is released and the grader returns to the dashboard.
- **All of the encounter's packages are paused while the request is pending.** Grading queues
  (`package_open_for_new_work_clause`) skip them for every slot, and direct package acquisition returns
  `409 no_eligible_work`.
- Reviewers in scope (admin, lab `data_manager`, project `project_pi` / `project_admin` / `data_manager`) get an
  in-app notification. If no scoped reviewer exists, global admins are notified.
- **Approve** runs the normal exclusion above; the request records the exclusion. **Decline** needs a note, which
  is sent to the grader, and the packages return to the queues.
- Any direct exclusion of the encounter also marks its pending request approved.

### `POST /api/grading/workbench/sessions/<session_uuid>/exclusion-request`

Grader endpoint (roles `ophthalmologist` or `field_ophthalmologist`; grading re-auth gate applies).
Headers: `X-CSRFToken`, `X-Workbench-Token`, `X-Workbench-Generation` (same as release/submit).
Body: `{"reason": "Images belong to different individuals"}` (required, max 2000).

- `201` `{"success": true, "request": {"uuid": "...", "status": "pending", "requested_at": "...", "already_pending": false}, "dashboard_url": "/grading/"}`.
  If the set already has a pending request, the session is still released and that request is returned with
  `already_pending: true`.
- `400` `{"success": false, "error": {"code": "validation_error", "message": "..."}}`: no reason, or not a package session.
- `404` `not_found`: session not active or not yours. Stale token: the usual workbench token error.

### `GET /api/encounter-set-exclusion-requests?status=pending|approved|declined`

Reviewer list, scoped like exclusions. `status` defaults to `pending`; pass an empty `status=` for all.

```json
{"success": true, "requests": [{
  "uuid": "...", "status": "pending", "encounter_id": 3447, "encounter_uuid": "...", "package_id": 3424,
  "project_id": 3, "lab_unit_id": 1, "role_slot": "resident", "reason": "...",
  "requested_by": "grader1", "requested_at": "...", "reviewed_by": null, "reviewed_at": null,
  "review_note": null, "exclusion_uuid": null
}]}
```

### `POST /api/encounter-set-exclusion-requests/<request_uuid>/approve`

Optional `{"note": "..."}` (or `HX-Prompt` header). Runs the exclusion; returns `200` with the request
(`status: approved`, `exclusion_uuid`). HTMX: `HX-Redirect` to the exclusions page.

### `POST /api/encounter-set-exclusion-requests/<request_uuid>/decline`

Required `{"note": "..."}` (or `HX-Prompt` header, as the page's Decline button sends). Returns `200` with
`status: declined`. Both actions return `409 conflict` if the request is no longer pending.

The **Verify → Excluded Encounter Sets** page lists pending requests above the exclusions, with Approve & exclude
and Decline buttons and a link to the encounter viewer.
