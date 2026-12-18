# Manual WAI inference for legacy ZIP encounters

The **Upload → Legacy ZIP WAI inference** page at
`/uploads/legacy-zips/wadhwani_inference` processes existing classical ZIP encounters
without assigning a project or converting their images. It also links from the
project WAI page. This feature has no ingestion hook, Beat schedule, automatic
submission, or mass selection beyond the current page (maximum 100 encounters).
Use **Select all eligible encounters on this page** above the table to select
the current page's ready encounters; it does not select records on other pages.

## Eligibility and image selection

The browser page is a pending work queue. It requests `status=outstanding`, which
includes failed/unattempted cases and unverified cases needing correction, while
excluding completed results for the selected workflow. `workflow=both` lists an
encounter when either model is unfinished; the existing general candidate API and
operator CLI retain their explicit status filters. Report filters do not restrict
which inference workflow may run.

The pending-workflow picker defaults to either DR/DME or glaucoma. The Eye labels
filter provides the missing-OD/OS view; there is no duplicate shortcut button.
The page versions its script URL to avoid cached scripts reading an obsolete
form layout. Loading, empty results and request errors have distinct states;
empty/error pages disable submission, and outdated filter responses are ignored.
Returning from another browser window does not refresh the queue; filter changes
and the Load encounters button refresh it. Rows display MRN and compact image/eye
counts, with a Lab-only column and four Present/Absent report/result columns.
Status lists total images, images missing OD/OS, and exclusions when present.
Excluded images stay in the total and are omitted from the missing-label count
and WAI image selection. Patient details remain read-only here.
Each ready ZIP row has a Submit button calling the existing manual job API with
only that encounter and its selected ready unfinished workflows; completed,
active and ineligible workflows are omitted. The existing session/CSRF and
server-side job/eligibility checks still apply. There is no automatic submission.

Candidate query additions:

- `dr_report`, `glaucoma_report`, `wai_dr`, `wai_glaucoma`: each accepts
  `all|present|absent`. Filters select whole encounters, never a subset of their
  images. Remidio report presence is a stored report record; WAI presence means
  a successful DR/DME report (including partial grading) or completed glaucoma
  grades for all selected labelled images. Failed attempts are absent results.
  Combine separate report filters for DR only, glaucoma only, both, or none.
- `age_status=all|present|missing`: checks nonempty stored age fields (including
  nested metadata), never the request-only120 fallback. Numeric0 and numeric or
  string ages such as74 count as present. Direct uploads have no encounter age
  and return no rows for present.
- `laterality=both_eyes`: selects encounters containing at least one recognized
  OD/right image and at least one OS/left image. Additional unlabelled images do
  not exclude the encounter. This selects whole encounters and does not change
  the images selected for inference.

- `report_status=all|dr|glaucoma|both|none`: DR and glaucoma mean that report only;
  both requires both Remidio report records, none requires neither.
- `disease_id=<positive integer>`: existing image task disease assignment.
  Historical ZIP files have no stored upload-disease column; WAI-created tasks
  (`legacy_wai_manual`, `madhunetra_dr_dme`) are excluded from this filter so new
  inference results do not become purported upload labels. Unknown stays unknown.
- Responses include `patient_id` (MRN), `has_dr_report`, `has_glaucoma_report`,
  `has_wai_dr_result`, `has_wai_glaucoma_result`, `image_diseases`, `review_image_id`,
  `review_url`, and scoped `diseases` options. The combined report-status and image
  disease API filters remain supported; these redundant controls are removed
  from the browser page.
- Verification links open a new tab and select the first image with missing
  OD/OS via `image_id`; selection can only reorder authorized encounter images.

`GET /api/remote-inference/legacy-zips/direct-candidates` returns pending classical
direct uploads for the existing glaucoma pathway. Authentication and the existing
clinical Lab Unit/hospital scope apply; project uploads are excluded. Dates filter
upload timestamps in UTC; report filters other than all/none and ambiguous-OD/OS
return no direct rows because direct uploads have no such stored fields. Disease
filters use the direct upload's actual `disease_id`. Responses contain `rows`
(`id`, `uuid`, `lab`, `disease`, `created_at`, `verification_status`, `verify_url`),
`total`, `page`, `page_size=25`, `labs`, and `diseases`. Successful AI grades for
the linked model are excluded. The page links to the existing direct verification
workflow; its ZIP batch button is disabled for direct uploads. No new direct
DR/DME submission pathway is introduced. Example:

```text
GET /api/remote-inference/legacy-zips/candidates?status=outstanding&workflow=both&laterality=ambiguous&report_status=none
GET /api/remote-inference/legacy-zips/direct-candidates?report_status=none
```

These reads need no CSRF token. Patient updates require session authentication,
the same encounter scope, and CSRF (form token or `X-CSRFToken`); the verification
POST accepts JSON above or form age/sex, redirects HTML forms with 303 to encounter
verification, and returns 400 on invalid age/sex, 404 out of scope, or 409 while an
inference job is active. No HTMX partial behavior is provided.

Only encounters with a ZIP, `is_set_based=false`, `project_id=NULL` and
`encounter_verified_status=verified` can run. ZIP verification is the authoritative
OD/OS review. Send every `encounter_files` image with a clear OD/OS label;
images with unknown OD/OS are excluded from both workflows without blocking
the other images. At least one labelled image is required. Missing/known macula
or disc focus never excludes an image. Unsupported format or inconsistent
parent/image lab/hospital lineage blocks the encounter with an explicit reason.
Missing optional image-level lab/hospital fields inherit the authorized parent encounter scope, matching grading-task lineage rules; populated conflicting fields still block submission. JPEG and PNG are supported. `ambiguous_image_count` reports excluded images; they remain available in the OD/OS review queue.

DR/DME additionally requires an enabled integration, valid output mappings,
patient identifier (1–30 characters), age (0–120), and at most ten images per eye.
For legacy ZIPs only, a missing age is sent as **120**, as authorized by the
operator; missing sex is omitted (the provider documents sex as optional).
Actual known age/sex are preserved and sent; invalid nonempty values still block
DR/DME. These defaults never populate patient metadata. The stored request
manifest records `demographic_assumptions` for fallback age and omitted sex.
Images are submitted
together under the original encounter UUID. More than ten images per eye blocks
DR/DME rather than splitting or truncating. A single assessed eye is allowed;
missing images never imply monocular status. Legacy patient age/sex may be entered
on the page when known; they are stored in encounter metadata with actor/time.
Do not fabricate patient metadata to satisfy the provider.

Glaucoma submits every selected encounter image through the existing per-image
WAI client. Unknown focus is omitted from the provider manifest. Existing glaucoma
image tasks are reused; missing tasks are created against the original image and
Lab Unit. Patient age/sex are not glaucoma prerequisites. No existing human grade
is modified. Successful DR/DME runs and glaucoma AI grades are reused; the page
retries failures and does not expose forced regrading.

## Authentication, scope and CSRF

All endpoints require an authenticated active session. System admins can process
classical ZIPs across valid labs. Other callers use existing classical uploader /
optometrist lab assignments or local-admin/data-manager hospital scope. Project
roles, including project PI, do not grant access to unassigned legacy records.
Parent and child lineage is checked. Workers reload the account, scope and
verification before execution; glaucoma rechecks between images. Out-of-scope
encounters/jobs return 404; inactive accounts return 403.

POST/PATCH require `X-CSRFToken` from the normal session. GET needs no CSRF token.
These endpoints return JSON, not HTMX fragments. The page calls the same APIs.

## Candidate API

`GET /api/remote-inference/legacy-zips/candidates`

Optional query parameters:

- `start`, `end`: inclusive **capture** dates in `YYYY-MM-DD`.
- `lab_id`: one permitted Lab Unit ID.
- `page`: positive integer; ZIP pages contain at most 100 encounters (direct upload pages remain 25).
- `workflow`: `dr_dme` (default) or `glaucoma`, for status filtering.
- `status`: `all` (default), `pending`, `failed`, `success`.

Returns `success`, `rows`, `page`, `page_size`, `total`, and permitted `labs`.
Each row contains `id`, `uuid`, `capture_date`, lab name, image count, eye counts,
known age/sex, verification URL and per-model `eligible`, `issues`, and `status`.
DR/DME includes report ID, stored error and per-image target grades when available;
glaucoma includes the number of graded images. A partial successful DR/DME report
counts as complete for filtering and is reused. Glaucoma complete requires an AI
grade for every image with a clear eye label for the currently linked model;
excluded ambiguous images do not prevent completion. Partial encounters remain
pending unless an ungraded image has a recorded failure. Invalid filters return
400. Candidate reads never call a provider or create tasks.

## Patient metadata

`POST /api/verification/legacy-zips/encounters/<id>/patient-metadata`

```json
{"age": 63, "sex": "female"}
```

Age is age at capture, not current age. Only these two keys are accepted; malformed
or unknown values return 400. This edits the original encounter's metadata using
the same scope as candidate access, preserving unrelated metadata. The form lives
only on encounter verification; the WAI page is read-only. The old WAI PATCH URL
returns 410 without modifying data. JSON returns
`{"success": true}`. It does not verify the ZIP or change eye labels.

## Queue a selected batch

`POST /api/remote-inference/legacy-zips/jobs`

```json
{"encounter_ids": [123, 124], "workflows": ["dr_dme", "glaucoma"]}
```

Select 1–100 distinct integer IDs and one or both workflows. Both must be eligible
when both are requested. Ineligible selection returns 409 with the reason; no
partial subset is queued. Invalid request shape returns 400. Returns HTTP 202:

```json
{"success": true, "token": "...", "status_url": "/api/remote-inference/legacy-zips/jobs/..."}
```

An existing active job by the same actor is returned instead of creating another.
Overlapping active jobs by another actor are rejected with 409. Broker failure
records a failed job and returns 503, allowing a new submission. There is one
job item per encounter/workflow. A failure in DR/DME does not prevent the glaucoma
item from running. Successes retain their native inference results and AI grades.

Example from a browser session:

```javascript
await fetch('/api/remote-inference/legacy-zips/jobs', {
  method: 'POST', credentials: 'same-origin',
  headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrfToken},
  body: JSON.stringify({encounter_ids: [123], workflows: ['glaucoma']})
});
```

## Read progress and results

`GET /api/remote-inference/legacy-zips/jobs/<token>`

Returns `success` and `job`: token, status (`queued`, `processing`, `done`, `partial`,
`error`), error summary and items (encounter UUID, workflow, state, result/error
details). Only the owner or an admin may read it, and current encounter scope is
rechecked. The browser polls while active and remembers the last job within the
browser tab. You may leave the page after acceptance. Reload the candidate list
for stored result summaries. DR/DME ZIP results also appear in WAI API Statistics.

Normal error summaries remain in `wai.log`; the temporary verbose DR/DME HTTP
request/response tracer has been removed. Original signed URLs, tokens, patient
payloads and full HTTP bodies are not logged by that tracer anymore. Already
written historical logs are not deleted by this change.

## Deployment and migration

Migration `a6d7e8f90123` adds an optional legacy `encounter_file_id` to DR/DME image
results with a foreign key, unique run/image constraint and exactly-one-source
check. Existing EncounterSet results keep their original linkage. The unified WAI
analytics view now includes both image sources. Upgrade/downgrade are idempotent;
downgrade refuses to discard legacy inference results. It is tested on `test-db`.

Deploy through an operator-approved web restart (which runs Alembic) followed by
`celery-general-worker` restart. This also activates removal of verbose logging.
There are no automatic provider calls on deployment. Start with one verified ZIP
and inspect its result before submitting more. Provider `grading_failed` responses
remain provider errors; local support cannot guarantee upstream model success.

## Operator-run CLI

The manual script uses the same scoped candidates and durable Celery jobs as the
page. It does not run on a schedule or bypass verification, OD/OS, metadata or
provider-limit checks. The named active account's lab/hospital permissions apply.
Run from the repository directory; Celery general worker must be running.

Preview 50 eligible encounters (no provider calls or job creation):

```bash
docker compose exec -u $(id -u):$(id -g) -e UV_CACHE_DIR=/tmp/.uv-cache web uv run --no-sync scripts/run_legacy_zip_wai.py --user main_admin --workflow both --limit 50
```

Submit those encounters manually:

```bash
docker compose exec -u $(id -u):$(id -g) -e UV_CACHE_DIR=/tmp/.uv-cache web uv run --no-sync scripts/run_legacy_zip_wai.py --user main_admin --workflow both --limit 50 --apply
```

`--workflow` accepts `dr_dme`, `glaucoma`, or `both` (default). Missing demographics
use the request policy above; the CLI retains checks against invalid supplied
age/sex and uses the shared workflow eligibility checks. `--limit` counts
eligible **encounters**, not images; use 50/100/500 or omit for all eligible matches.
`--start YYYY-MM-DD`, `--end YYYY-MM-DD` and `--lab-id ID` restrict capture dates/lab.
The default `--status unfinished` includes pending/failed work and skips successful
results; glaucoma partial encounters remain unfinished. `--status failed` selects
explicit failed statuses; `--status all` includes successes for reuse, not forced
regrading. Active encounters are skipped. If both models need work, both must be
eligible; if one already completed successfully, only the unfinished model runs.

The script snapshots selected IDs first, then queues **one encounter job at a time**,
waiting for completion before submitting the next. There is no artificial gap.
Skip reasons are grouped without individual image UUIDs. It prints `Encounter N of total`, job state, each workflow/image result and running
completion/failure counts. A private 0600 logfile under `/tmp` inside the web
container is printed at startup; `--log-file` chooses a new path. No image bytes,
patient demographic values or signed URLs are logged.

`--stop-on-error` stops after the first failed/partial job. Polling defaults to
5 seconds (`--poll-seconds`); maximum wait is one hour per encounter
(`--timeout-seconds`). Timeout or Ctrl+C stops further submission; an accepted job
continues in Celery. Wait for it to finish before rerunning. Permissions and
eligibility are rechecked by the normal service/worker. An unrelated already-active
job for the named account causes the script to stop rather than misattribute it.
No restart is needed for the CLI itself; it uses the existing legacy ZIP worker.

## Correct ambiguous OD/OS labels

Use **Upload → Review ZIP OD/OS**, choose **Eye labels → Ambiguous OD/OS only**
on the legacy WAI page, or open:

```text
/uploads/legacy-zips/wadhwani_inference?laterality=ambiguous
```

The existing candidate API accepts `laterality=all` (default) or
`laterality=ambiguous`, combined with capture-date/lab/model-status filters. Invalid
values return 400. The ambiguous filter selects verified ZIP encounters with at
least one missing, `cannot_tell`, or otherwise unrecognized eye label. Candidate
rows include `ambiguous_image_count` and the existing `verify_url`. Recognized
OD/OS aliases are normalized consistently with inference selection. Pagination
and totals are computed server-side within the caller's existing scope.

Click **Set OD/OS (N)** to open that encounter's existing verification page in a
new tab. Select an image and choose **OD (Right)** or **OS (Left)**. The existing
verification form saves the label with its normal session/CSRF protection.
Refresh the WAI list after saving; an encounter leaves the ambiguous queue when
all its image eye labels are clear. Existing age/sex, centering and encounter
verification status are unchanged by eye-only edits. No inference is triggered.

The legacy verifier now accepts missing optional child lab/hospital fields for
ZIP encounters under an authorized, complete classical parent, matching WAI and
grading-task lineage. Populated conflicting child scope, project-owned children,
out-of-scope parents and incomplete parent lineage remain rejected. Non-ZIP
verification retains its complete child-lineage requirement. This makes the old
NULL-hospital ZIP images visible/editable without changing any stored scope IDs.

## Review a legacy ZIP image

The encounter editor at `/verify_remedio/edit/<encounter_id>?image_id=<image_id>`
shows laterality, fundus field, referral or image-positive status, and the
verifier's observation. To omit an unusable image, select **Exclude image as
ungradable** and save a reason. To reverse the decision, select **Include image**
and save the corrected tags. A restored image with missing tags returns the
encounter to pending verification. Excluded images remain in the editor and
are ignored by the missing-tag check, both WAI submissions, and new grading
assignments. Existing grades and provider results remain available.

The editor displays the latest encounter DR/DME run and the primary result for
each submitted eye, the selected image's DR/DME evidence when present, and its
glaucoma result. Glaucoma coverage counts eligible labeled images with an AI
grade. These results remain tied to the image and eye recorded in the provider
run.

### `GET|PATCH /api/verification/legacy-zips/encounters/<encounter_id>/images/<image_id>`

Requires a logged-in session and legacy ZIP verification scope. Administrators
can review classical ZIPs. Local administrators and data managers are
hospital-scoped. Uploaders and optometrists need an assigned lab. The image
must belong to the specified project-less ZIP encounter and match its lab
and hospital lineage. The browser form can also POST to the same URL using
`csrf_token`. JSON mutations require `X-CSRFToken`.

- `GET` returns `{"success": true, "review": {...}, "wai": {...}}`.
  `wai` contains `dr_dme_status`, per-eye `eye_results`, optional
  `image_result`, `glaucoma_status`, `glaucoma_result`, and coverage counts.
- `PATCH` saves the full review and returns `{"success": true, "review": {...}}`.
  The successful browser form redirects to the edited image.
- `400` indicates an invalid review. `side` accepts blank, `right`, `left`, or
  `cannot_tell`. `centering` accepts blank, `macula`, `disk`, or `cannot_tell`.
  `referral` accepts `yes`, `no`, or `missing`. `observation` and `reason` allow
  at most 2,000 characters. `disposition` accepts `included` or `excluded`, with
  a nonblank `reason` required for exclusion.
- `404` indicates a missing or out-of-scope encounter or image. `409` indicates
  queued or processing WAI work for the encounter. Retry the edit after it
  finishes.

```bash
curl -X PATCH -b cookies.txt -H 'X-CSRFToken: <token>' -H 'Content-Type: application/json' \
  -d '{"side":"","centering":"","referral":"missing","observation":"","disposition":"excluded","reason":"Non-fundus image"}' \
  'https://<host>/api/verification/legacy-zips/encounters/<encounter_id>/images/<image_id>'
```
