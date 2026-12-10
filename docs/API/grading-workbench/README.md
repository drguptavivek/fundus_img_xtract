# Grading Workbench API

The grading workbench API is the transport boundary for ordinary, linked, and
EncounterSet package grading. It uses the existing Flask/Jinja/JavaScript
interface; no React, TypeScript, PixiJS, WebGL, or GPU-specific client is part
of this module.

## Authentication, authorization, and CSRF

Two credentials are accepted: the web session cookie (with the CSRF token on
mutations) or a mobile bearer access token (grader PWA; no CSRF token needed,
none is sent by browsers automatically). Bearer sessions must also pass the
30-minute inactivity gate: after 30 minutes without a user request every
route here answers `401 {"success": false, "error": {"code": "reauth_required"}}`
until the client re-authenticates (`POST /api/mobile/v1/auth/reauth` or a
passkey assertion). The lease heartbeat does not count as activity.

For bearer-only requests, invalid or expired access credentials return HTTP
`401 {"success": false, "error": {"code": "invalid_access_token", "message":
"Access token is invalid or expired."}}` before CSRF validation, without a login
redirect or clearing the browser session. This also applies to the bearer-enabled
viewer and image-metadata APIs. Cookie-authenticated requests retain CSRF checks,
including when an Authorization header is also supplied. Responses are private
and must not be cached. Refresh using `POST /api/mobile/v1/auth/refresh` with
`{"refresh_token": "...", "device_id": "..."}`, then retry once with the new
access token; invalid/revoked refresh credentials require sign-in again.
The workbench proactively refreshes within five seconds of access-token expiry
and retains unsaved observations in page memory while a request fails. Keep the
page open until a save succeeds; reloading can discard unsaved changes.

- All endpoints require an authenticated `resident` or `ophthalmologist`.
- Task access is checked against the user's disease, project, role-slot, and
  lab-unit allocation.
- Cookie-authenticated mutations require `X-CSRFToken` (or a form CSRF token).
- Session reads and mutations use `Cache-Control: no-store, private`.
- A session token is returned only when a session is acquired or resumed. Send
  it as `X-Workbench-Token`, with the integer generation in
  `X-Workbench-Generation`.

## Workbench contract

Every response uses schema version 1 and contains a durable lease, a
configuration fingerprint, normalized source/profile context, and one or more
panels. Panels expose task-qualified field names, grades, grading features,
annotation policy/classes/tools, current grade, normalized media metadata,
EncounterSet scope identity, and image position. Encounter-level targets
deliberately have no primary media object; the HTML workbench uses clickable
thumbnail cards from the scoped image panels to show their live per-image grade
results instead. Pending images use a red status pill, and selecting a card
returns directly to that image target.

Every Resident, Resident 2, and Arbitrator allocation has one fixed 30-minute
window from initial acquisition. Heartbeats preserve the session within that
window but never extend it. An incomplete package session remains resumable
only by its owner. At expiry, partial grades for that package slot are written
to the append-only submission audit and removed before the targets are released.

Supported image sources are `encounter_file`, `direct_image_upload`, and
`encounter_set_image`. `patient_encounter` is a valid non-image target.

### Browser loading and recovery

The HTML workbench loads the initially active image with high priority. After
that image and the initial page finish, it loads each remaining image panel and
its metadata serially in target order. Inactive full-resolution images do not
receive a `src` until their turn, preventing package workbenches from competing
for bandwidth with several simultaneous image requests.

The browser API wrapper reads the response body before parsing JSON. HTML error
pages, login redirects, and temporary server restarts therefore produce a
controlled workbench message rather than exposing a JSON parser exception.
Network, HTTP 429, and HTTP 5xx draft-save failures retain the dirty draft and
retry after two seconds; validation and authentication errors require user
action and are not retried indefinitely.

Final grade submissions are never retried automatically. A rendered workbench
uses one idempotency key for its single submission attempt. If the transport
fails after the request is sent, write controls remain disabled and the browser
asks the grader to reload with GET to read authoritative server state. Browser
Back/Forward restoration also reloads with GET; it never restores a submitted
form for another POST. The server-side idempotency record remains a duplicate-
delivery safety boundary, not a client retry mechanism.

Each image panel includes the CDR/RDR measurement controls in the viewer
toolbar. The grader marks the disc diameter and cup segment on the active
image; the viewer calculates cup-to-disc and rim-to-disc ratios. **Done** adds
the normalized measurement tag to the active target's comment and triggers the
normal draft autosave path, then exits measurement mode so zoom and filter
controls are available again. **Clear CDR/RDR** resets the current points and
returns the open tool to disc-diameter step 1.

## Endpoints

### `GET /api/grading/workbench/me/active-sessions`

Lists the current user's unexpired sessions for resumption. Tokens are never
included. The server-rendered Grading Dashboard uses the most recent row to
show a right-aligned **Resume grading** action.

### `POST /api/grading/workbench/acquire`

```json
{"disease_id": 4, "role_slot": "resident", "lab_unit_id": 8}
```

The lab is optional. `queue` is optional and selects the next-work pool:

- `"legacy"` (default): the dashboard's **Legacy & Image Grading** pool. It
  never serves tasks of project-owned EncounterSet packages (those are listed
  in the Project EncounterSet panel), using the same filter as the legacy
  pending counts, so a count and its Start Grading action agree.
- `"project_encounter_set"`: only tasks of project-owned EncounterSet packages.

Any other value returns `403` with `"A valid grading queue is required."`.
In both pools a package task is offered only when its package is still open
to the caller for that slot (the rules of the package endpoint below), so a
counted package can always be opened. The chosen pool is stored on the
session's `queue_request.pool`; `save_next` continues in the same pool, and a
package session (acquired via the package endpoint) continues in the project
pool when the package belongs to a project.

Selection, linked/package expansion, configuration
snapshotting, task locking, and durable lease creation occur in one database
transaction. Candidate authorization is bulk-resolved before the selected
task is locked. At most one active session per user/slot and one active lease
per task/slot are permitted.

### `POST /api/grading/workbench/linked-followups/acquire`

```json
{"primary_disease_id": 1, "linked_disease_id": 2}
```

Acquires the next eligible linked-disease follow-up without representing the
group as an EncounterSet package.

### `GET /api/grading/workbench/me/submissions?limit=50`

Returns the current user's accepted, rejected, and conflict events with
per-task before/after grade revisions and annotation-set identities.

### `POST /api/grading/workbench/tasks/{task_uuid}/sessions`

Acquires a specified task after canonical primary-linked redirection and the
same eligibility, state, and lease checks as queue acquisition. The request
body contains `role_slot`.

### `POST /api/grading/workbench/grades/{grade_id}/revision-session`

Acquires the current user's grade for revision after revision-window,
allocation, ownership, and durable lease validation.

### `POST /api/grading/workbench/packages/{package_uuid}/sessions`

Acquires the visible targets in a frozen package for the supplied `role_slot`.
For adjudication, every target in each disputed scope is returned: matched
targets have `editable: false` and a `consensus` object containing the matched
result, while mismatched targets have `editable: true`. Package allocation,
revision-window, and completeness rules remain
authoritative. Resident 2 requires a complete Resident package submission;
Arbitrator requires a complete Resident 2 package submission. Individual image
grades without that package submission never unlock the next slot.

### `GET /api/grading/workbench/sessions/{session_uuid}`

Loads an active session using both token headers.

### `POST /api/grading/workbench/sessions/{session_uuid}/resume`

Rotates the session token and increments its generation. Older tabs receive
`session_superseded`. Package and explicit revision sessions created before
the revision-target editability fix are repaired on resume only when their
full leased target set still exactly matches the package's current visible
target set; editability is recalculated and a real target-set or allocation
change remains a conflict.

### `POST /api/grading/workbench/sessions/{session_uuid}/heartbeat`

Refreshes liveness without extending the fixed 30-minute allocation deadline.
The lease response includes `configuration_refreshed`. When true, the package
is still wholly ungraded and its grading choices were refreshed after an admin
scheme change; browser clients reload the same active session. Other
configuration conflicts continue to return `configuration_changed`.

### `PUT /api/grading/workbench/sessions/{session_uuid}/draft`

Autosaves the current editable target observations for the active session. The
request uses the same token, generation, CSRF, configuration fingerprint, and
`observations` shape as submission, but grade selection may be `null` while the
grader is still working. The target set must exactly match the editable lease.

Drafts are stored on the workbench session and returned through each panel's
`draft_observation` when the session is loaded or resumed. They restore grade
choices, comments, selected features, and annotation geometry without creating
official `Grade` rows, advancing package state, or unlocking the next grader.
An accepted final submission clears the draft atomically with grade creation.

### `POST /api/grading/workbench/sessions/{session_uuid}/release`

Releases all leased targets without creating grades. Expired sessions are also
released by the expiry service.

### `POST /api/grading/workbench/sessions/{session_uuid}/exclusion-request`

Package sessions only. Body `{"reason": "..."}`. Flags the grading set for exclusion review, releases the
session, and pauses the set for all graders until a reviewer decides. Returns `201`. See
[Encounter Set Exclusions API: grader exclusion requests](../encounter-set-exclusions/README.md#grader-exclusion-requests).

### `POST /api/grading/workbench/sessions/{session_uuid}/submit`

```json
{
  "action": "save_next",
  "idempotency_key": "1b63f62f-09bc-44f8-91f4-b82bbda1c110",
  "configuration_fingerprint": "sha256-value",
  "package_revision": 7,
  "observations": {
    "task-uuid": {
      "disease_grading_id": 12,
      "comment": "optional",
      "selected_feature_ids": [31],
      "annotation_policy_revision": 4,
      "feature_geometry": {"version": 1, "grid": {"rows": 8, "cols": 8}, "items": []}
    }
  }
}
```

`observations` must exactly match every editable leased target. Package mode
also requires the frozen package revision and commits all targets atomically.
`save_next` commits the current submission before acquiring the next workbench.
When another workbench is acquired, `next_workbench` includes its DTO, private
session token, and a server-generated `workbench_url`. The same response also
stores the token in the authenticated browser session, so HTML clients should
navigate directly to `workbench_url`; they must not construct or revisit a
legacy `/grading/grade/{disease_id}/{slot}` URL. If no next work is available,
the completed submission still returns success with a null workbench and a
reason code.

Annotation instances support bounding box, rectangular segmentation, ellipse,
freeform polygon segmentation, pyramid, and brush-mask geometry. Brush masks
may include sparse PNG tiles up to 256x256;
dimensions, duplicate positions, byte limits, and SHA-256 checksums are
validated server-side. Normalized annotations belong to the resulting `Grade`
through an `AnnotationSet`; `feature_geometry_json` remains a compatibility
projection for the existing UI and exports.

## Error shape

```json
{
  "success": false,
  "error": {
    "code": "configuration_changed",
    "message": "Grading configuration changed. Reload before submitting.",
    "field_errors": {},
    "reload_required": true,
    "details": {}
  }
}
```

Common conflict codes include `active_session_exists`, `lease_conflict`,
`session_expired`, `session_superseded`, `configuration_changed`, and
`annotation_policy_changed`.

## Clients

Two server-rendered hosts consume this API with the same session controller
(`static/js/grading-workbench-session.js`) and the same body partial
(`templates/grading/_workbench_body.html`):

- the web workbench at `/grading/workbench/<session_uuid>`;
- the grader PWA at `/grader/workbench/<session_uuid>` (see
  `docs/16-NewFeature/grader_pwa/README.md`).

Both authenticate with the normal session cookie and send `X-CSRFToken`,
`X-Workbench-Token` and `X-Workbench-Generation` on every mutation. The
`submit` response's `next_workbench.workbench_url` always points at the web
page; a host that wants Save & Next to stay inside itself passes
`workbench_url_template` (for example `/grader/workbench/{uuid}`) to the body
partial and the controller builds the next URL from
`next_workbench.workbench.lease.session_uuid`.
