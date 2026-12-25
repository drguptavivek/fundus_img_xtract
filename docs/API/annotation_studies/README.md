# Synthetic annotation study API

This increment opens one assigned local EncounterSet photograph and records an independent ungradable reading. The application defaults to disabled. Set `ANNOTATION_STUDIES_SYNTHETIC_PROJECT_ID` to the numeric ID of the synthetic P02 project in the test environment. No endpoint creates assignments. The [test fixture](../../../tests/unit/annotation_studies/test_read.py) provisions the project, media, protocol-pinned run, assignments and attempts. See the [access map](../../04-Grade/annotation_study_access.md) for the broader study policy and its pending decisions.

## Assignment access

Every route requires an authenticated session and the named assignment's reader. The reader needs an active project or project-lab grant for ophthalmologist or optometrist, an active project and an active lab mapping. The source must still belong to that project and lab. The service checks the exact pinned local variant, digest, native width and height, and EXIF orientation. It returns 404 for another reader's assignment, a revoked grant or an unavailable pin. Invalid session authentication uses the application's login behavior.

The photo uses an assignment URL and returns PNG or JPEG with `Cache-Control: private, no-store`. The native dimensions and EXIF orientation describe the stored pixels. The response passes the approved variant through unchanged. The JSON and HTML responses omit the media source UUID, storage details, selection evidence and peer answers.

## Requests

Prefix these paths with `/api/annotation-studies/assignments/{assignment_id}`. The assignment identifier is an opaque UUID.

| Method and path | Request | Response |
| --- | --- | --- |
| GET the assignment | None | Protocol, current version, answer snapshot, native dimensions, orientation, photo URL and submission receipt when locked |
| GET `/photo` | None | Exact image bytes |
| PUT `/draft` | Current version and complete replacement answer snapshot | New version and workspace snapshot |
| POST `/submission` | Current version, complete answer snapshot and UUID idempotency key | Locked version, answer snapshot and receipt with ID and submission time |

Send the session CSRF token in `X-CSRFToken` for JSON mutations. HTML forms include a `csrf_token` field. A draft starts at version zero. Fetch the current version again after a 409. Submissions with the same key, starting version and canonical answers return the original receipt after reauthorization. A changed request against a locked attempt returns 409. Invalid answers return 422 with an `errors` object keyed by question ID.

Example JSON body for the first draft:

```json
{
  "version": 0,
  "answers": {
    "gradability": "ungradable",
    "ungradable_reasons": ["blur"]
  }
}
```

Example JSON body for the submission after that draft:

```json
{
  "version": 1,
  "answers": {
    "gradability": "ungradable",
    "ungradable_reasons": ["blur"]
  },
  "idempotency_key": "fcb2441b-65cc-4d14-9438-dba32cb6bc58"
}
```

## HTMX

The page at `/annotation-studies/assignments/{assignment_id}` keeps the photograph outside the questionnaire fragment. Requests with `HX-Request: true` receive that fragment on assignment GET, draft save and submit. HTMX mutations send form-encoded fields using question IDs, with repeated fields for multiple-choice selections. Gradability and reason changes save a draft and replace the applicable questions. The form drops inactive answers during a branch change. The JSON endpoint returns a validation error if its caller sends inactive answers. The page displays 409 conflicts and 422 answer errors in the same fragment. A successful submit replaces editing controls with a receipt confirmation. The synthetic fixture has no queue for a next assignment.

The frozen synthetic protocol includes gradable and partial choices for branch testing. Submission is enabled for the ungradable branch, with at least one coded reason and text for Other. The complete clinical rubric, curated cohorts, repeat reading, clinical sign-off and real-data rollout are tracked in the [implementation plan](../../04-Grade/annotation_studies_implementation.md).
