# EncounterSet background verification

The EncounterSet browser's **Verify all date** and **Verify all month** actions queue durable Celery jobs. You can close the page after the job is accepted. Reopening the browser for that project reconnects to your latest job; progress reports queued, processing, verified, skipped, and failed encounters. Per-date results are collapsed under Date details; errors have their own expandable list. Reload after successful completion updates encounter badges and hides the finished progress panel. Jobs with verification failures or unresolved control quotas retain a compact warning. Active jobs reconnect after reload. Completed history remains available through the job API.

## Authorization and scope

All endpoints require an authenticated, active session. The caller must be a system `admin` or hold an active project-wide `project_pi` or `data_manager` role grant for the selected project, matching the project-actions menu. A global PI/data-manager role alone does not replace the project grant; lab-scoped grants cannot queue whole-project jobs. Encounter selection and each worker mutation also apply the normal verification roles and project/lab scoping. The worker reloads the initiating account and rechecks its current permissions for each encounter. Revocation, disabled accounts, deleted encounters, or changed project lineage produce an item error rather than a mutation.

Job status is available to the initiating user, or a system admin. Other users receive 404. Date/month selection is performed server-side; clients cannot supply arbitrary encounter IDs or image lists.

## Create a job

`POST /api/projects/<project_id>/encounter-set-verification-jobs`

Send JSON with exactly one field:

```json
{"date": "2026-10-30"}
```

or:

```json
{"month": "2026-10"}
```

Session mutations require `X-CSRFToken`. Example JavaScript:

```javascript
const response = await fetch('/api/projects/3/encounter-set-verification-jobs', {
  method: 'POST',
  credentials: 'same-origin',
  headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrfToken},
  body: JSON.stringify({date: '2026-10-30'})
});
const {job} = await response.json();
```

Success is HTTP 202 with `success: true` and a `job` DTO. Repeated submissions while the same user has an active verification job for the project return that existing job instead of enqueueing duplicate work. The returned per-date inventory identifies the active job's actual selection. A later submission after completion selects only encounters still pending.

## Read progress

- `GET /api/encounter-set-verification-jobs/<token>` returns a job.
- `GET /api/projects/<project_id>/encounter-set-verification-jobs/latest` returns the caller's latest job, or `job: null`.

No CSRF token is needed for GET. Both return JSON only, with no HTMX fragments. The browser polls every two seconds; verification does not depend on polling.

Example DTO:

```json
{
  "success": true,
  "job": {
    "token": "<token>",
    "project_id": 3,
    "status": "processing",
    "total": 30,
    "queued": 15,
    "processing": 1,
    "verified": 13,
    "skipped": 0,
    "failed": 1,
    "dates": [{"date": "2026-10-30", "total": 30, "queued": 15, "processing": 1, "verified": 13, "skipped": 0, "failed": 1}],
    "errors": [{"encounter_uuid": "<uuid>", "date": "2026-10-30", "message": "Cannot finalize: ..."}],
    "sampling_requested": 4,
    "sampling_selected": 3,
    "sampling_shortfall": 1,
    "sampling_unknown": 0,
    "sampling_busy": 0,
    "error": null,
    "status_url": "/api/encounter-set-verification-jobs/<token>"
  }
}
```

`sampling_requested`, `sampling_selected`, and `sampling_shortfall` aggregate only attributable, tracked quotas. `sampling_unknown` counts quotas needing historical/missing-assignment reconciliation; their selected counts are unknown, not zero. `sampling_busy` counts allocations with temporarily locked candidates. These sampling results do not change the encounter verification success/failure count.

Job states are `queued`, `processing`, `done`, `partial_error`, and `error`. Terminal error details remain available after navigating away. Already verified or excluded encounters are skipped if completed between selection and processing. Successful items are not reprocessed on worker redelivery.

## Verification behavior

Each encounter uses one transaction to lock the encounter/images, validate required image-routing and referral metadata, mark images reviewed, record verifier identity/time, preserve re-verification history, and create grading tasks using the same domain service as individual verification. A validation failure rolls back that encounter's image-review and grading changes; the job records the error and continues. Workers do not perform HTTP calls to the web app or sleep between image reviews.

Bulk verification does **not** run or enqueue WAI inference. Use the separate WAI action for inference.

For a referral-positive encounter with an empty positive-disease list, verification derives DR, AMD, and glaucoma positives from parsed Remidio attachment reports and maps them to the project's grading/referral disease options. Existing disease selections are preserved. Negative findings for another disease do not cancel a positive report, and an image-quality warning does not erase an explicit positive result. If no supported disease can be derived, the existing validation error still requires manual attention.

The browser's encounter detail DTO and the Verify workspace preview these same report-derived Positive Diseases for pending referral-positive encounters with no saved selections. Viewing does not write to the database; save or successful finalization persists the choices. Existing selections, negative referral decisions, and verified/excluded records are preserved.

Missing Referral Yes/No is first derived from stored attachment findings. If still missing, verification returns 409 and rolls back that encounter. Run the project's pending report OCR action, wait for completion, then retry; when reports cannot supply a result, set Referral explicitly on the Verify page.

## Errors

Errors use `{"success": false, "message": "..."}`:

- 400: malformed JSON, missing/both date and month, invalid date/month.
- 403: absent project-wide data-manager permission, inactive user, or denied mutation such as read-only impersonation.
- 404: job not found or not visible to caller.
- 409: no pending authorized encounters in the selected window.
- 503: queue dispatch failed; the durable job/items are marked error, and a later submission can retry.

The worker module is `celery_tasks.tasks.verification_tasks`, on the existing `maintenance` queue consumed by the general worker. Deployment needs a general-worker restart followed by web restart, after active browser-driven verification completes. No database migration is needed.
