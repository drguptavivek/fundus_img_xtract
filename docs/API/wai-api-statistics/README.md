# WAI API Statistics API

Statistics use two materialized branches: `ai_inference_runs_mv` for image task
inference and `encounter_ai_inference_runs_mv` for encounter DR/DME, including
legacy ZIPs. The scheduler and inference batch completion refresh both branches;
writes made outside those paths appear after the next refresh. Options and
summary responses are cached for 60 seconds per user and query string, with a
shared cache version invalidated after refresh. Migration `b7e8f9a01234` creates
the encounter materialization and indexes; downgrade restores the live-join view.

JSON endpoints for the `/analytics/wai-api-statistics` page. All endpoints require one of:

- `admin`
- `local_admin`
- `data_manager`
- `analytics_viewer`

Rows are scoped by analytics hospital/lab access. Admin users see all rows. Local admins see their hospital. Other non-admin users are limited to their assigned lab units in their hospital.

All endpoints are `GET` and do not require a CSRF token.

## Shared Filters

Supported query parameters:

- `disease_id`: repeatable integer
- `project_id`: repeatable integer; the sentinels `direct_image` ("Direct Image") and `legacy_zip` ("Legacy ZIP") select project-less rows of that kind and can be mixed with project ids; `none` selects any project-less row. `filter-options` lists Direct Image and Legacy ZIP first, when such rows are in scope.
- `ai_model_id`: repeatable integer
- `result_type`: repeatable, one of `positive`, `negative`, `inconclusive`
- `inference_status`: repeatable, one of `success`, `partial`, `failed`, `running`, `queued`
- `capture_start`: `YYYY-MM-DD`
- `capture_end`: `YYYY-MM-DD`
- `inference_start`: `YYYY-MM-DD`
- `inference_end`: `YYYY-MM-DD`
- `page`: integer, result endpoints only
- `page_size`: integer, result endpoints only, maximum `100`

Data is read from `wai_api_statistics_rows_v` with `is_latest_for_task_model = true`. The view combines task-scoped Wadhwani Glaucoma runs from `ai_inference_runs_mv` with encounter-scoped MadhuNetrAI DR and DME target results. Each returned result identifies its `disease_name`; DR/DME rows also identify `inference_kind=encounter_dr_dme`.

## Options

`GET /api/analytics/wai-api-statistics/options`

Returns filter choices available within the caller's scope.

```json
{
  "diseases": [{"id": 2, "label": "Glaucoma"}, {"id": 3, "label": "DR"}, {"id": 4, "label": "DME"}],
  "projects": [{"id": 2, "label": "ICMR-VG"}],
  "models": [{"id": 1, "label": "wai_glaucoma_ver1 1"}],
  "result_types": ["positive", "negative", "inconclusive"],
  "inference_statuses": ["success", "partial", "failed", "running", "queued"]
}
```

## Summary

`GET /api/analytics/wai-api-statistics/summary`

Returns cards and month-wise counts for the selected filters.

```json
{
  "cards": {
    "images": 120,
    "encounters": 80,
    "positive_images": 12,
    "positive_encounters": 10,
    "failed_runs": 3,
    "inconclusive_runs": 1
  },
  "monthly": [
    {
      "month": "2026-07-01",
      "images": 120,
      "encounters": 80,
      "positive": 12,
      "negative": 105,
      "inconclusive": 1,
      "failed": 3
    }
  ]
}
```

## Image Results

`GET /api/analytics/wai-api-statistics/images`

Returns paginated image-wise latest inference rows.

```json
{
  "rows": [
    {
      "inference_run_id": 564,
      "inference_kind": "glaucoma_task",
      "task_id": 123,
      "disease_name": "Glaucoma",
      "project_title": "ICMR-VG",
      "image_source": "encounter_set_image",
      "image_uuid": "uuid",
      "normalized_capture_date": "2026-07-30",
      "inference_status": "success",
      "result_type": "negative",
      "ai_grade_name": "Normal",
      "ai_probability": 0.0123,
      "thumbnail_url": "/media/encounter-set/image/uuid/thumbnail",
      "viewer_url": "/analytics/encounter/view/123"
    }
  ],
  "pagination": {
    "page": 1,
    "page_size": 25,
    "total": 120,
    "total_pages": 5
  }
}
```

## Encounter Results

`GET /api/analytics/wai-api-statistics/encounters`

Returns paginated encounter-wise groups. Encounter result is positive if any image is positive, negative if all latest rows are negative, otherwise inconclusive.

```json
{
  "rows": [
    {
      "normalized_patient_encounter_id": 123,
      "patient_identifier": "MRN",
      "project_title": "ICMR-VG",
      "normalized_capture_date": "2026-07-30",
      "latest_inference_at": "2026-07-30T15:30:00+00:00",
      "image_count": 2,
      "run_count": 2,
      "failed_count": 0,
      "encounter_result_type": "negative",
      "image_results": [
        {
          "inference_kind": "encounter_dr_dme",
          "disease_name": "DR",
          "status": "success",
          "result_type": "negative",
          "ai_grade_name": "No DR",
          "image_uuid": "uuid"
        }
      ],
      "viewer_url": "/analytics/encounter/view/123"
    }
  ],
  "pagination": {
    "page": 1,
    "page_size": 25,
    "total": 80,
    "total_pages": 4
  }
}
```

## Retry Failed Inference

`POST /api/analytics/wai-api-statistics/inference-runs/<inference_run_id>/retry`

Queues a retry for the selected latest failed inference run. Requires one of:

- `admin`
- `local_admin`
- `data_manager`

The request must include the standard `X-CSRFToken` header.

The endpoint only retries task-scoped Glaucoma rows that are:

- visible within the caller's analytics scope
- the latest run for that task/model
- currently `failed`

Failed encounter-scoped DR/DME runs are retried from the Encounter DR-DME screening workflow, where the durable request ID is reused and stale attempt image state is cleared first.

Response:

```json
{
  "success": true,
  "job_token": "job-token",
  "queued_task_id": 123,
  "image_uuid": "uuid",
  "image_filename": "image.jpg",
  "previous_error_code": "execute_failed",
  "job_url": "/uploads/encountersets/wadhwani_inference/jobs/job-token"
}
```
