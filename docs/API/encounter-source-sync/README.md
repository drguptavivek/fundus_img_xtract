# EncounterSet source sync

The EncounterSet Browser actions menu can sync the selected day or month with the project's configured Remidio and IIT-K sources. The progress dialog reports each provider separately. Closing the dialog leaves the jobs running.

| Action | Behavior |
| --- | --- |
| Update metadata | Updates tabular source fields on linked encounters. This includes nonblank MRN corrections. It skips file downloads and new encounters. |
| Update files | Checks file inventories for linked encounters. Remidio imports newly available images and reports. IIT-K reconciles the files at its supported gaze positions. |
| Update full | Applies both updates to linked encounters. |
| Fetch missing | Runs the source import for the selected period, including exams or sessions that have no local encounter yet. |

Updates use the existing Remidio exam or IIT-K session link. MRN corrections update the local identifier and hospital UHID in encounter JSON. Admins can find the old MRN, new MRN, and previous JSON UHID in the Sensitive Operations audit details under `remidio_mrn_correction` or `iitk_mrn_correction`. The actions preserve verification records, tasks, and grades.

## Queue a range

`POST /api/encounter-sets/projects/{project_id}/source-sync` requires a browser login, project-wide sync permission or system admin access, and an `X-CSRFToken` header. Both dates are inclusive and use ISO format. The server reads the source configuration for the selected project. It does not accept connection or configuration identifiers from the client.

```json
{
  "start_date": "2026-12-01",
  "end_date": "2026-12-31",
  "mode": "update_existing_full"
}
```

Supported modes are `update_existing_metadata`, `update_existing_files`, `update_existing_full`, and `historical_manual` for **Fetch missing**. A successful response is HTTP 202 with `data.job_ids` keyed by provider and a `data.progress_url`. Invalid date ranges, unsupported actions, unavailable sources, and requests outside project scope return HTTP 400 with a message.

## Read progress

`GET /api/encounter-sets/projects/{project_id}/source-sync/progress?job_id=123&job_id=124` requires the same login and project scope. The browser polls this URL while a job is queued or active. Each entry in `data.jobs` includes its source, status, total and finished items, and failure count. Counts represent provider work items for the selected dates. Missing jobs return HTTP 404 and out-of-scope projects return HTTP 403.

For metadata and full updates, `metadata_records_updated` is the number of distinct encounters whose metadata changed for that provider. An MRN and other metadata changes to one encounter count once. File-only jobs and older jobs without record-level counts return `null` for this field. The dialog shows **OK** when processing ends.

## Refresh one encounter

`POST /api/encounter-sets/{uuid}/refresh-source` requires login, fetch permission on the encounter's project and lab scope, and CSRF. The per-user fetch throttle applies. Remidio retrieves the linked exam using the original date and site. IIT-K refreshes the linked source session. The response includes `data.images_added`, `data.mrn_updated`, and `data.metadata_updated`. The browser refreshes the selected encounter after a change. A Remidio date pull that omits the linked exam returns HTTP 409 with `source_refresh_failed`.
