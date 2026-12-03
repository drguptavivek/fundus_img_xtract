# Legacy ZIP age/sex OCR backfill

The legacy ZIP loader stored patient identifiers and capture dates but did not
populate structured patient age/sex. Older DR and glaucoma report PDFs carry these
fields. The shared report OCR now captures explicit **Age** and **Gender/Sex**
labels and fills missing encounter metadata using the existing conventions:
`patient_age_yrs` (integer years at capture, 0–120) and `sex`
(`male`, `female`, `other`). Existing values, including nested patient metadata,
are preserved. No source PDF/page metadata or review flags are added.

The sampled 300 dpi A4 pages are 2480×3509 pixels. DR fields occur near y=460;
glaucoma age near y=783 and gender near y=906. The extractor reads that header
band, reconstructs visual word order and checks independent OCR layout modes.
It retries small label/value crops when needed. A final tight age-line fallback
excludes the rule/date line and, when useful, enlarges the crop; block/line OCR
modes must still agree at confidence 85 or higher. Unclear, conflicting,
low-confidence or unsupported age units are omitted, not guessed. A clear field
may be filled while the other remains empty. One clear report page is sufficient. If that page does not yield a still-missing
field, the next page of the same PDF is tried (for example, glaucoma after DR).
Existing age/sex values remain untouched; conflicting readings are omitted.

Normal report OCR uses the same extractor. Its existing disease-result tuple and
DR/AMD/glaucoma handling remain compatible. Extracted age/sex are applied only to
missing canonical metadata. Extraction failure does not prevent disease OCR.

## Manual one-time backfill

**The operator runs this manually.** It is not scheduled, does not enqueue
inference, and does not require a web restart. Use the OCR container, where
Tesseract is installed. Start with a read-only preview:

```bash
docker compose exec -u $(id -u):$(id -g) -e UV_CACHE_DIR=/tmp/.uv-cache celery-ocr-worker uv run --no-sync scripts/backfill_legacy_zip_demographics.py --limit 10
```

Then fill missing fields:

```bash
docker compose exec -u $(id -u):$(id -g) -e UV_CACHE_DIR=/tmp/.uv-cache celery-ocr-worker uv run --no-sync scripts/backfill_legacy_zip_demographics.py --apply
```

It processes one PDF per legacy unassigned ZIP encounter, trying further pages
only until missing fields are clear, one encounter at a time, with
**no artificial gap between PDFs**. It prefers an available original PDF and can use
a split DR/glaucoma page if needed. Local and existing S3-backed PDFs are supported.
Encounters already containing age and sex are skipped before OCR. Encounters
without an available PDF are counted in the initial summary.

After **every PDF** the terminal and private logfile show:

```text
PDF 1 of 1947 | encounter_id=123 | SUCCESS | fields=patient_age_yrs,sex | updated=1 would_update=0 skipped=0 errors=0
```

`PREVIEW_CLEAR` means readable values were found without writing. `SUCCESS` means
missing fields were filled; `SKIPPED` means nothing could safely be filled;
`ERROR` reports the exception class without source paths or patient text. Counters
and elapsed time are printed at completion. Uncertain values are not stored or
flagged for review. No patient names, raw OCR text, age/sex values, or source
filenames are printed in the backfill logs.

The default logfile is a timestamped, permission-0600 file under `/tmp` **inside
the OCR container**, printed at startup. Set `--log-file /tmp/my-backfill.log` to
choose another new file; existing files are not overwritten. Ctrl+C stops the run;
completed per-encounter updates remain committed. Rerunning preserves existing
values and fills only remaining missing fields. Verification status, clinical
reports, images, grades and project assignments are unchanged.
