# Screenings browser

`GET /screenings/` defaults to **Legacy ZIPs**: encounters with a ZIP source and no project. Use the Screening source selector and Search button to show an individual project or All authorized screenings.

The `project_id` query parameter accepts `legacy_zip` (default), `all`, or a positive project ID. Invalid values return HTTP 400. Search (`q`), pagination (`page`), and detail links preserve the source selection; detail Previous/Next navigation remains within that source and the actor's authorized records. Clear removes the search text while retaining the selected source.

The selector narrows the existing access boundary. Admins retain their existing access; classical upload/optometrist/manager users remain confined to authorized classical Lab Units. Selecting a project never grants access to its encounters. Project options are drawn from encounters already within that boundary. Existing project workflows remain available through the EncounterSet browser.

This feature uses server-rendered GET pages and adds no JSON endpoints or mutations. Source filtering affects counts and pagination before rows are loaded. Direct detail URLs retain their existing record authorization checks.

Each card shows stored patient age and sex, with a dash when unavailable. Nested patient metadata takes precedence over legacy top-level demographic keys; age zero is preserved and no inference-request default is shown as patient data.

Remidio referral status and WAI result pills use the same derivation and presentation rules as the EncounterSet browser. WAI pills show the model family, positive marker, highest recorded grade and model tooltip. Both legacy ZIP image grades and EncounterSet image grades are read in batches; only AI grades contribute, never human grading or OCR report rows. When saved referral status is missing, Remidio findings are summarized from attachment metadata and saved DR/AMD/glaucoma reports. This is read-only and triggers no OCR or inference. Missing WAI grades display “No result recorded”; that does not assert that a job has never been submitted.
