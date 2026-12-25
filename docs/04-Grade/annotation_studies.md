# Project annotation studies

Design specification for Beads epic `fundus_img_xtract-tgkp`. This describes proposed functionality. It does not change the current clinical grading workflow.

The unit of work is **one reader completing every applicable section for one image**. A primary reader, the same reader returning for a masked repeat, and an adjudicator each produce separate records. Clinical grades and AI results can identify candidates but never populate a new reader's answers.

## From project to reading queue

| Wizard step | Decision | Frozen record |
| --- | --- | --- |
| Scope | Select project, authorised source datasets, modality, disease, sites, labs and intended use | Eligible population, evidence cutoff, source coverage and permissions |
| Candidates | Build a named set with nested ALL, ANY and NOT filters | Rule version, matched evidence, inclusion or exclusion reasons and membership |
| Views | Compare captures, assess quality, select representative views | Exact approved image variant, digest, dimensions, eye, encounter, alternates and overrides |
| Partitions | Lock patient assignments and select development folds or fixed validation | Seed, strata, patient groups, duplicate checks and balance report |
| Subsets | Name work lists within the frozen parent and partition | Members and parent version |
| Protocol | Select a published questionnaire and preview branches | Revision, feature definitions, geometry rules and reader instructions |
| Allocation | Choose eligible readers, reads per image, batch sizes, capacity, repeat policy and expert pool | Preview counts and publish assignments once |

Changing a saved query or replacing pixels creates a new version with a visible difference report. Recheck current permissions on every read and export. Permit images with no clinical grading task. Do not duplicate an image because it has several supporting tasks.

### Candidate evidence and selection

Reuse the filters in `analytics/route_dataset_curation.py` and `project_review/result_filters.py`. Distinguish Remidio patient or encounter results (API or OCR) from Wadhwani image results bound to a specific model, version and inference. Support any grader, grader role, earlier grades, consensus, final after review, actual review decisions and disagreement. Identify the scheme, date, evidence unit and latest versus any historical match. Display missing records, failed sync intervals and incomplete history explicitly. Missing is unknown. Prior dataset membership distinguishes included, explicitly excluded and never assessed. Check actual training or export exposure separately.

Show distinct patients, encounters, eyes, eye-visits and images. A patient signal opens the encounter without assigning a positive label to both eyes. If R1 triggered selection but R2 is the clearest disc view, allow an exact-match policy to keep R1 or a same-eye policy to select R2. Preserve R1 as evidence without copying its label or annotation. Route uncertain laterality for review.

Default to at most one eligible photograph per eye per encounter. Also support all views, top N, one per field, an index visit or one per eye across visits. Choose the relevant field before ranking sharpness. Mask diagnosis and prior results during manual quality review. Preserve alternatives, tie-breaking rule and override reason. If all views fail, record the failure and retain the screening denominator.

Record sharp, slightly blurred, blurry and unusable separately from task gradability. Offer sharp only or sharp plus slightly blurred. Hold unassessed cases for review. Record illumination, field and disc visibility separately. Manual ratings work independently of automatic scoring. Any automated integration must validate Linux AMD64 CPU inference, exclude retinal borders from processing and scoring, and run in shadow mode before activation. Training is tracked in `fundus_img_xtract-i88v`.

### Prevent leakage

Reserve the test population before enrichment for development. Use approved identity links across eyes, alternate views, repeat visits, prior releases, fundus and OCT. Resolve exact and near duplicates, and quarantine unresolved linkage. Keep a patient in one partition. Never equate a local patient number across hospitals without verification. Restrict holdout media and labels from developers.

For cross-validation, rotate grouped folds within development and refit on development before final testing. For three permanent lists, use fine-tuning, fixed validation and locked test. Operational subsets can overlap inside one partition. Preserve independent screening and enriched challenge cohorts separately. Report rejection and missingness alongside accepted-image performance.

## Complete glaucoma photography questionnaire

Publish a versioned codebook, examples and calibration cases before collecting study reads. Preview the questionnaire with each branch. The proposed list has 13 signs. Confirm the definition of other bleeding and its distinction from disc haemorrhage with the clinical lead.

1. **Gradability.** Gradable, partially gradable or ungradable. For ungradable photographs require one or more reasons such as blur, exposure, opacity, missing field, artefact or wrong image. Record other reasons as text. This completes the short branch. Partial assessments keep structure-specific cannot-assess options.
2. **Feature matrix.** Record present, absent, uncertain or cannot assess for each applicable sign. Unanswered remains incomplete. Cover tigroid fundus, saucerisation, vessel bayonetting, visible lamina cribrosa pores, notching, nasal and temporal peripapillary atrophy as separate items, vessel tortuosity, disc haemorrhage, other retinal haemorrhage, venous occlusion, arterial occlusion and RNFL loss.
3. **Localisation.** For each present sign apply its protocol rule for required, optional or no geometry. Allow multiple boxes or outlines for separate lesions. Diffuse signs can be classification only. Changing an answer invalidates conflicting geometry in the active revision.
4. **Disc and cup.** Capture separate masks and check contour quality and cup containment. Record unassessable structures explicitly.
5. **Disc orientation.** Ask whether the disc looks tilted with yes, no, uncertain and cannot assess options. Show the automatically proposed long axis. Accept, adjust, reset or mark unassessable.
6. **Vessels.** Trace vessels according to the specified minimum branch size and mark ignored regions independently of background.
7. **Overall photographic classification.** Normal, suspect, glaucoma, indeterminate or ungradable, with protocol-defined confidence and comments. Keep model suggestions and derived ratios hidden until the independent decision is locked.
8. **Review and submit.** Show missing applicable answers and invalid geometry. Validate on the server, lock the entire submission and open the next assignment. Preserve revisions and distinguish a photographic assessment from a clinical diagnosis.

### Fast disc and cup review

Offer two ways to draw the same editable closed contour. With a mouse, place a few points around the boundary and preview a smooth curve through them. Click the first point or choose Close to finish. Drag, insert or remove points, and add closely spaced points to preserve a notch. With Apple Pencil, trace the outline continuously or in connected strokes. Show a thin live preview. Lifting the pen pauses drawing. Snap nearby endpoints together with visible feedback and ask before bridging a gap. Either input can switch to point editing without retracing.

Keep stroke width independent of pressure. In pen-only drawing mode reserve fingers for navigation and ignore stray contacts during a stroke. Preserve the source trace and preview conservative smoothing. Allow comparison with the unsmoothed trace, reject self-intersections and rasterise the confirmed path in native image coordinates. Test the same contour across zoom, pan, rotation, undo and reload using a desktop mouse and a physical iPad with Pencil.

Open a magnified view centred on the disc with a margin of surrounding retina. Keep a full-image reset. Show thin, contrasting, labelled outlines by default. Hold Space or press a visible control to compare with the clean photograph. Toggle disc, cup or both at the same zoom. Lock the inactive layer. A reader reviewing their own draft sees only that attempt, including on repeats.

Confirm disc and cup separately. For a small error, drag the contour locally or mark two anchors and trace the corrected arc. Highlight the segment being replaced before applying it. Preserve the rest of the contour and the other structure. Provide brush add/erase for raster masks, undo, redo, reset, redraw and keyboard or touch alternatives. Flag a cup extending outside the disc for correction or documented review without silently clipping it. Recheck the axis after disc changes. Save the draft before navigating away.

In expert review only, use the same viewport to cycle independent outlines, show disputed boundary segments and jump directly to the next difference. Permit choosing the disc from one submission and the cup from another, then revalidate the pair. Save the result as a new reference revision. Compare time per reviewed image, full redraw rate and residual discrepancies in the pilot.

### Point and segment editing for disc and cup

Use the same editing controls for either outline. Select the active layer explicitly. Start with points, a traced outline or an adjustable ellipse converted to an editable path. Keep straight and curved segments together in one closed path. Reuse the existing polygon editor's hit testing and point interactions where possible.

| Selection | Grader action | Result |
| --- | --- | --- |
| One anchor | Drag it or nudge with arrow keys | Move that point and its handles, affecting only the adjoining segments. |
| Path between anchors | Tap or click Add point on the boundary | Insert an anchor exactly on the path without changing its shape. Split a cubic segment at the selected position. |
| One anchor | Delete point | Preview the join between its neighbours. Prevent collapse of the outline or a self-intersection. |
| Curved segment | Drag the curve or adjust its tangent handles | Change local curvature with endpoints fixed. Use linked handles for smooth joins and independent handles for corners or notches. |
| Two anchors | Select an arc, then Straighten | Highlight the chosen route around the closed outline. Allow switching to the other arc. Replace only the confirmed arc and its intermediate points with one straight line. |
| Straight segment | Choose Curve and bend it | Preserve both endpoints. Undo restores the exact earlier geometry, including removed points. |

For example, to correct a small cup margin, add an anchor on each side of the error, select the intervening arc and straighten or bend it. Preserve the opposite arc, even when the selection crosses the closing point. Keep controls accessible via visible buttons without keyboard modifiers. Provide preview, cancel and single-step undo for each operation.

Store source-coordinate anchors, segment types, handles and closure alongside the derived mask. Do not reconstruct editable curves from the raster mask after reload. Check mask alignment, cup containment and axis validity on commit. Test insertion without shape change, deletion at the closing point, mixed line and curve round trips and isolation of the inactive layer.

### Peripapillary atrophy on colour photographs

Record photographic alpha and beta appearance independently as present, absent, uncertain or cannot assess. Record confidence in the boundary separately. Use nasal and temporal answers as preliminary observations and reconcile them with location after disc tracing. Do not require a complete ring. A clinically visible region with an indistinct boundary may be left unsegmented with a reason.

For a beta-appearing crescent adjacent to the confirmed disc, select its two ends on the margin, choose the shared disc arc and trace the outer border. Preview the filled region. For an adjacent alpha zone, reuse the relevant part of the beta outer border and trace the outer pigment change. Where beta is absent, alpha can follow the disc-side boundary. Allow independent closed contours for disconnected patches, multiple sectors, full annuli with holes, and explicit ignored or unclassifiable regions. Never force alpha to surround beta. Keep shared boundaries aligned and flag affected regions for review after a parent contour changes.

Keep disc, alpha and beta masks separate and check for unintended overlap. Decide how the scleral ring is handled in the published codebook. Do not label the ring alone as definite beta atrophy. Preserve the photographic beta appearance separately from OCT-defined beta and gamma. Derive nasal and temporal extent only with verified eye and image orientation. Report pixel areas and zone-to-disc area ratios, with independent expert review of disputed presence, extent or boundaries.

Method references include [OHTS photographic grading](https://www.aaojournal.org/article/S0161-6420%2814%2900672-1/fulltext) and [OCT distinction of beta and gamma](https://pubmed.ncbi.nlm.nih.gov/23462744/).

### Optional drawing assistance

For magnetic tracing, preview the proposed edge between mouse anchors or within a narrow corridor around a pen stroke. Lowering the edge threshold admits weaker edges. The search radius independently limits how far a path can move. Freeze accepted arcs. Recompute only the selected arc on request, offer a manual bypass and keep undo available. Compare [Cornerstone3D Livewire](https://github.com/cornerstonejs/cornerstone3D/blob/main/packages/tools/src/tools/annotation/LivewireContourTool.ts) and [OpenCV Intelligent Scissors](https://github.com/opencv/opencv/blob/4.x/modules/imgproc/include/opencv2/imgproc/segmentation.hpp).

For superpixel painting, partition the visible region into small similar areas. Preview the region under the pointer, drag to add or subtract, then split or correct an imperfect boundary with a freehand tool. Changing granularity must preserve committed pixels. The [archived JS Segment Annotator](https://github.com/kyamagu/js-segment-annotator) illustrates this interaction. Store native masks, accepted curves and assistance metadata independently of the rendering library. Test both aids before enabling them in a reading protocol.

### Versioned terminology

Keep a stable local identifier for each question, answer, finding, site, mask class and measurement. In the protocol builder, offer reviewed mappings with scheme, code, display, version, method, laterality, units, reviewer and mapping status. Pin the mapping revision with the protocol and export it with the readings. Leave uncertain matches explicitly unmapped. Graders use familiar labels.

For [DICOM CID 4281](https://dicom.nema.org/medical/dicom/current/output/chtml/part16/sect_cid_4281.html), distinguish DCM 131256 (cup to disc area ratio), 131257 (vertical ratio) and 131258 (horizontal ratio). Preserve the actual measurement convention. Never substitute an oblique major-axis measurement for vertical. Use physical area only with validated calibration. LOINC 71484-0 and 71485-7 specify left and right ophthalmoscopic cup-disc ratio respectively. They are not automatic equivalents for photographic measurements.

Check persistence of tracking identifiers, finding and site codes from `utils/feature_geometry.py` through storage and export. For [DICOM segmentation](https://dicom.nema.org/medical/dicom/current/output/chtml/part03/sect_C.8.20.4.html), map the segmented property category, type and appropriate anatomy separately. Metadata alone does not constitute a DICOM SEG or structured report. Require valid source references, conformance and independent round-trip checks before claiming either format.

### Disc long-axis contract

Derive the proposal from the reader's own completed disc contour, including contours extracted from brush masks. Fit an ellipse in source pixel coordinates, accounting for display transforms. Draw the major diameter through the fitted centre and clip to the disc contour. Allow endpoint adjustments at any zoom and keyboard adjustment. Keep the mask unchanged. A fragmented, degenerate or nearly circular contour may lack a stable axis. Offer manual placement or cannot assess without inventing an orientation.

Store the original proposal, method version, source mask revision, final endpoints, reader action, length in pixels and angle relative to image vertical modulo 180°. Use the same coordinate convention across display, comparison and export. Reversing endpoints leaves orientation unchanged. Compare axes by the smaller angular difference modulo 180°. Editing the disc invalidates confirmation and prompts a new proposal, including during adjudication. Keep earlier confirmed versions for audit.

Disc ovality can be derived from the fitted major and minor diameters. Keep image-vertical cup-to-disc ratio separate from measurements along the major axis. The subjective tilt assessment is independent of the image angle. No foveal landmark, anatomical vertical or three-dimensional tilt estimate is required.

## Independent grading and concealed repeats

Reuse project allocation eligibility and the cooldown concepts in `services/intra_rater_service.py`. Prevent duplicate primary assignments to one reader. Keep prior answers, masks, grades, model outputs, repeat markers and selection reasons out of reader payloads. Allow audited reassignment without discarding submitted work.

Choose the percentage per reader and specify whether the denominator is unique eligible images or eligible primary tasks. Preview the rounded counts, seed, optional strata, washout from original submission and any shortages. Sample without replacement and insert fresh complete questionnaires among ordinary work. Pin the original pixels and protocol. Never sample a repeat again. For 1,000 images with three primary readers and 10% repeats, the expected workload is 3,000 primary reads and 300 repeats when eligibility and rounding permit. Repeat pairs measure intra-reader reliability and never add consensus votes.

## Reference review and release

Lock independent assessments before unblinding the reviewing expert. Show reader aliases, source photograph, optional overlays, uncertainty and a discrepancy queue. Preserve original readings, computed proposals and approved references as distinct layers.

| Evidence | Review rule |
| --- | --- |
| Feature, gradability or final class | Refer disagreements including 2-to-1 splits. Keep uncertain, cannot assess and missing distinct. |
| Boxes | Match same-feature instances one-to-one using overlap, relative size and centre distance. Allow calibrated tolerance for minor displacement. Refer unmatched lesions, count differences and ambiguous matches. |
| Masks | Compare only valid pixels. Display vote fractions, disputed regions, overlap and boundary differences. Mark ties and missing coverage. Check cup containment and vessel continuity. |
| Axis | Review discordant tilt answers, unstable axes and angular differences above the protocol tolerance. Reconfirm against the approved disc. |

An expert can select, edit, combine, reject, redraw or defer a specific finding without repeating the whole questionnaire. Record the reason, reviewer, source revisions, rule version and approval time. Sample agreements for quality control. Resolve conflicts of interest and reopen stale decisions. An unresolved required target blocks release of that target.

Report inter-reader agreement before adjudication and intra-reader agreement on paired repeats. Separate feature agreement, lesion matching, mask overlap, boundary distance, angular error and class agreement. Report missingness, denominators and patient-clustered uncertainty. Export explicit approved revisions, separately authorised individual layers, codebook, quality decisions, split manifest and checksums. Verify round trips against the exact image pixels. The existing role-priority choice in `datasets/annotation_export.py` cannot select the research reference.

## Application boundaries

Use a cohesive study service with typed contracts and documented API endpoints under `api/`. Enforce project and lab scope, CSRF, permissions and version conflicts server-side. Research submissions need independent geometry ownership alongside the existing grade and intra-rater owners. Keep clinical consensus and legacy exports intact.

Use HTMX for counts, wizard steps, conditional questions, allocation preview and review queues. Swap dependent controls together while keeping the viewer mounted. Preserve zoom, pan, undo history and unfinished strokes. Serialize draft saves, reject stale writes and show saved, pending or failed state. Reuse `project_annotations`, the geometry editor and viewer tools. Apply modern web guidance for keyboard access, labelled controls, focus restoration and validation after interaction. Test standalone fragments and complete pages.

AMD photography can supply its own field selection, grading scheme and geometry policies. Glaucoma OCT needs study, series, volume and B-scan identities, scan quality, orientation, physical spacing, layer or surface geometry and a volume viewer. Screenshots cannot supply missing volume coordinates.
