# Implementation plan for retinal annotation studies

Read alongside the [workflow specification](annotation_studies.md) and [model and data plan](annotation_model_plan.md). This is a proposed build sequence. Beads epic `fundus_img_xtract-tgkp` owns status. A suffix such as `.6` expands to `fundus_img_xtract-tgkp.6`. The smaller numbered changes below are implementation instructions within those issues. Record the last verified change and evidence on its parent issue when pausing.

## Delivery order

Start with A1 and B1. First prove one short, ungradable reading can be saved, resumed and submitted against synthetic media. Then prove one complete independent read. Do this before optimising drawing tools, growing cohorts or running inference. A second development lane can build selection and partitions against the same media contract. A third can inventory models and data. Keep shared schema migrations serial. Use different file owners for independent lanes and integrate through tested DTOs.

| Milestone | Beads in build order | Observable exit |
| --- | --- | --- |
| Foundations | .1 and .2, then .6 | One scoped image, immutable protocol and isolated research attempt |
| First reader | .8 with a test-only assignment fixture | Short branch reloads and submits with no clinical writes |
| First curator | .3 → .4 → .5, then .7 with .6 | Frozen image subset, reproducible split and two independent assignments |
| Full read | .8 → .22, .18 and .9 | Complete gradable photograph with revisable contours, marks, axis and final assessment |
| Reliability | .10 after .7 and .8 | Same reader repeats blindly after the chosen interval |
| Reference | .11 after .7, .9 and .22 → .12 after .18 too | Disputes resolve to separate, reviewed reference revisions |
| Release | .21 after .2, then .13 after .10, .12 and .21 | Auditable, reproducible package tested against source pixels |
| Pilot | .14 after .13 and .22 | Development-only pilot report and explicit scale-up decision |
| Model development | .24 → .25 → .26 and .27, plus separate sharpness issue `fundus_img_xtract-i88v` | Reproducible external baselines and untouched local evaluation |
| Model integration | .15 after .4 and i88v, .28 after .4, .26 and .27 | Independently disableable shadow results on Linux AMD64 CPU |
| Later extensions | .19 and .20 after .18, .16 and .17 after .13 | Evaluated drawing aids, AMD configuration and a distinct OCT workflow |

The standalone editor trial (.23) was cancelled. Do not resume it or import its files. **PPA means brush strokes or boxes only.** Keep curve editing for disc and cup. Automated quality, centring and localisation are required workstreams but are not prerequisites for manual data collection.

## Contracts to settle once

- Put domain logic, ORM models, DTOs, exceptions and validators in a cohesive proposed `annotation_studies/` module. Add thin `api/` endpoints registered on the existing API blueprint, with request and response examples in `docs/API/annotation_studies/`. Page routes render the shell. Keep full pages, HTMX fragments and JSON clients on the same authorised services.
- Use opaque public IDs. Each command carries project context, target revision and expected version. Derive the actor from the authenticated session. Re-authorise media, lists, counts, workers and downloads. A frozen membership never grants continued access. Do not put patient identifiers, file names or answers in browser URLs, logs or job keys.
- Proposed records are a study, media reference, cohort version and membership, evidence snapshot, partition assignment, protocol revision, reading run, assignment, attempt, submission revision, geometry, review decision and release. Keep table names provisional until checking model registry conventions. Reuse existing structures when they preserve these invariants.
- Media identity is source kind + immutable source identifier + approved variant + content digest + native size and orientation. Attach an authorised linkage key for patient, visit, verified eye and capture family. Pin the exact served pixels. Store coordinates in native pixels and retain reversible transforms for display and model crops. Changes to source pixels invalidate reuse.
- Proposed transitions are draft → frozen for sets, draft → published for protocols, pending → claimed → draft → submitted for attempts, and pending → resolved or unresolved → approved for reference items. A correction creates a successor revision with a reason. Never overwrite locked work. Approval records pin the inputs they reviewed.
- Make publish, submit, repeat scheduling, backfill and export idempotent. The same key and body return the same result. A changed body with that key or a stale expected version produces a conflict. Enforce uniqueness in the database and test competing requests. Keep locks and transactions short. Queue jobs after commit.
- Proposed API behaviour uses 422 for invalid answers with stable item IDs, 409 for changed state, and repository-consistent denial or non-disclosure for unauthorised objects. Return JSON by default. Document each HTMX response and invalid-form swap. Include CSRF on every mutation and explicit macro imports in standalone fragments.

## Synthetic fixture shared by all stages

Create two projects with distinct lab scopes. Give a curator access to one, two eligible readers, a third reader with limited capacity, an independent expert, a release operator and a revoked user. Use drawn test patterns with known polygons, never patient files.

| Fixture | Expected behaviour |
| --- | --- |
| P01, visit 1, right R1/R2/R3 and left L1/L2 | R1 has a positive model result. R2 is sharper and ungraded. Best-per-eye can choose R2 and L1. Only R1 has that model result. |
| P01, visit 2, edited R1 copy and linked OCT | One patient partition, no extra vote from the derivative. Index visit and per-visit policies give different counts. |
| P02, only ungradable views | Zero selected for sharp-only training, retained in the screening flow and available in a quality study. |
| P03, known negative, missing inference for another version | Model-version-specific negative differs from missing. |
| P04, two tasks and a changed review | One capture. Several evidence records, time-dependent final grade, previous exclusion and later inclusion. |
| P05, conflicting eyes or unresolved linkage | Manual exception. No silent selection or test assignment. |
| P06, second project, same local patient number | No inferred cross-hospital match. Denied actor cannot discover counts, thumbnails or exports. |
| P07, two close lesions, near-circular disc, faint cup | No greedy double matching. Axis may be unassessable. Missing cup is distinct from an empty mask. |

## A. Access, media and storage foundations · .1

1. **Map existing authority.** Trace `datasets/authorization.py`, `media/authorization.py`, `authz/project_access.py` and `grading_allocation/service.py`. Produce an operation-by-role test matrix for curate, publish, read, adjudicate, release and download. Check actual enforcement before choosing role mappings. An eligible reader must not acquire cohort browsing through assignment.
2. **Start with a read-only source adapter.** Resolve one authorised EncounterSet photograph from `grading/workbench/sources.py` and return the typed media contract. Test approved versus original variant, inaccessible bytes and revocation. Do not expose storage paths.
3. **Extend source coverage.** Add legacy ZIP and direct-upload fixtures. Resolve laterality, camera, field, verification and quality with provenance. Do not guess laterality from ordering. Multiple tasks must map to one capture. Mark unsupported joins unknown.
4. **Study storage.** Generate an additive migration for project study and approved media identity. Exercise upgrade, downgrade and repeated upgrade on test-db. Test that existing grading task creation and legacy datasets remain unchanged.
5. **Study API.** Create, name and read one study through authorisation and audit. Verify duplicate requests, wrong scope, empty allowed labs, revoked access and permission-aware counts. Use this first page to prove HTMX and JSON agree.
6. **Source readiness.** Add aggregate coverage by source, date and lab. Include latest successful sync and failed intervals. Check previously observed Remidio sync failures before claiming complete evidence. Do not modify sync configuration in this feature.

## B. Protocols and terminology · .2 → .21

1. **Question contract.** Define stable IDs, response type, available answers, mandatory condition, cardinality, allowed tools, localisation rule and optional code bindings. Reuse `project_annotations/contracts.py` and `project_annotations/service.py`. Keep presentation text out of identifiers.
2. **Branch evaluator.** Implement a small allowlisted expression tree referencing prior answers. Reject missing targets, cycles, incompatible answer types and unreachable required questions. Unit-test present → absent, partial → ungradable and restoring a prior branch. Do not silently reactivate old geometry.
3. **Smallest questionnaire.** Publish a test version with gradability and mandatory reason on No. A partial answer enables item-specific cannot-assess. Freeze content and instructions. A version change must not alter an existing assignment.
4. **Clinical draft.** Encode the 13 signs in the specification. Distinguish disc haemorrhage from other bleeding. Keep nasal and temporal PPA questions, with independent alpha and beta appearance and location. Add location requirements, disc/cup, subjective tilt, axis, vessels, overall photographic class and optional comments. Review definitions and example images with the study lead before publication.
5. **Builder.** Add ordered sections, edit and duplicate question, allowed answers, conditional rules, soft deletion of drafts and a branch preview using the same evaluator as submission. Show the effect of edits on dependent questions. Validate on the server before publishing.
6. **Quality form.** Reuse the engine for a shorter independent quality study. Rate global focus, disc focus, field, coverage, illumination and artefacts separately. Do not show automated suggestions while gathering reference labels.
7. **Controlled terminology.** Add a mapping revision per local concept. Pin scheme, version, value, display, method, laterality, unit, reviewed status and source. Keep unmapped labels explicit. Verify the distinctions in the specification against LOINC and DICOM context groups. Prevent physical unit conversion from uncalibrated pixels.
8. **Mapping round trip.** Follow tracking IDs from `utils/feature_geometry.py` through DTO, database, reload, review and export. Demonstrate a coded observation, an unmapped feature and a source-method mismatch. Defer claims of DICOM SEG or SR conformance until valid files have been independently checked.

## C. Independent assignments and a working short branch · .6 and first part of .8

1. **Persistence.** Keep run, assignment, reader and attempt separate. Primary uniqueness is run + media + reader. A repeat links privately to its primary. Add a revision number and one active draft per attempt. Use a test-only factory until the allocation UI exists.
2. **Geometry ownership.** Inspect `grading/workbench/models.py` and its existing exactly-one-owner constraint. Add research revision ownership or an equivalent isolated association. Preserve clinical and intra-rater constraints and uniqueness. Refuse downgrade that would discard research records. Exercise all legal owners and multi-owner rejection.
3. **Acquire and resume.** Adapt relevant checks from `grading/workbench/sessions.py`. Fetch only the assigned variant and protocol. Deny another reader, an expired session and a revoked project. Never call clinical queue acquisition or ordinary grade writes.
4. **Save one answer.** Start with the ungradable branch. Save draft with expected revision. Reload in a fresh session. Simulate two tabs saving in reverse order. Reject stale writes and offer reload without losing unsent work.
5. **Submit once.** Missing reason returns the question ID. A valid reason locks one revision, even under duplicate submit. Verify no changes to Grade, Consensus, GradingTask and existing intra-rater records before and after success or rollback.
6. **First UI proof.** Use the existing workbench layout patterns. Keep the viewer mounted while a radio selection changes the relevant questionnaire fragment. Submit, show success and navigate to the next item only after confirmation. Test keyboard focus, CSRF, disabled controls, returned error state and direct fragment rendering.
7. **Payload budget.** Measure a realistic vessel mask against the existing 5 MiB draft threshold in `grading/workbench/drafts.py`. Validate tile dimensions, bounds, encoding and digest. If needed, stage tiles separately, reference them by authorised immutable IDs and finalise atomically. Verify an interrupted upload cannot produce a partial submission.

## D. Candidate selection · .3

Work from `analytics/route_dataset_curation.py`, `project_review/result_filters.py`, `review/task_review.py` and the `CuratedDatasetItem` contract in `models.py`. Existing membership is keyed to a grading task. Keep legacy editing and export intact.

1. **Create a named draft.** Scope a query to one study and collect stable image references, including ungraded media. Import an existing dataset with linked task evidence. Retain included, explicitly excluded, never assessed and outside-version statuses separately. Test P04 with two tasks and one image.
2. **Filter grammar.** Implement typed predicates with bounded nested ALL, ANY and NOT groups, check operators against a field allowlist and bind SQL parameters. Missing information stays unknown, including under negation. A missing inference cannot satisfy a negative label filter. Add explicit missing and unknown filters.
3. **Clinical evidence.** Add disease, grading scheme revision, grader, role, answer and date. Provide any historical, first, latest and as-of. Distinguish consensus, final after review and the review answer itself. Test overwritten answers and partial history. Do not offer lifetime coverage where unverified.
4. **Machine evidence.** Map Remidio API and OCR separately, preserve quality and missing-view referral reasons. Bind Wadhwani to the specific model, version, target and run. The existing glaucoma AI role filter alone cannot guarantee the model. Test a patient result without an eye and two AI versions returning opposite results.
5. **Prior exposure.** Match named dataset version by capture, eye, encounter or linked patient. Track export and known training use independently. An excluded image is not automatically safe for holdout. Keep any unknown external exposure in the audit.
6. **Preview.** Return counts by patient, encounter, eye, eye-visit and image, matched reason groups and unknown counts. Paginate with stable ordering. Show a short worked explanation on a selected image. Benchmark query count against many tasks and prevent N+1 lookups.
7. **HTMX wizard.** Debounce preview edits. Ignore superseded requests, refresh options and counts together, keep back navigation and show filter errors beside the affected rule. Disable freeze when displayed counts are stale. Never reveal previously authorised options after a scope change.
8. **Freeze.** Re-evaluate current permissions and source versions, compute additions and removals since preview and require a fresh preview if changed. Record the final filter tree, cutoff, evidence IDs and values, reasons and image version. Verify a later source update cannot mutate a published cohort.

## E. Capture selection · .4

1. **Group.** Cluster by linked patient, encounter, verified eye and modality. Group derivatives under their actual source. Display alternates side by side with a native-resolution toggle. Isolate disputed eye labels instead of resolving them from file order.
2. **Manual screen.** Hide disease and AI labels. Rate focus, disc visibility, field, artefacts and task suitability. Provide sharp-only and sharp-plus-slight filters. Mark blurry, unusable and unassessed distinctly. Save the original assessment, reviewer correction, reason and timestamp.
3. **Policy.** Implement exact image first, then best per eye per encounter. Make field eligibility a prerequisite. Add top N, all, one per field and index-visit selection with deterministic tie-breaking. When bilateral pairing is requested choose a common visit first. Unit-test P01 with five original views and a retake.
4. **Review exceptions.** Permit manual replacement with provenance. Keep rejected alternates and trigger evidence. If every view fails, select none and retain the reason. Deliberately include failures in a separate quality study. Never require a model or fabricate a normal image.
5. **Version.** Freeze selected capture IDs. Switching from one eye view to another after publication creates a new version and new work. No answer, mask, metric or box follows the swap. Compare selected counts with all screening denominators.

## F. Partitioning and subsets · .5

1. **Define evaluation before enriching.** Choose endpoint, population, unit and required precision. Reserve the test population using the authorised sampling frame before any AI-positive or disagreement enrichment. The split service operates on the frame saved in D, even if the curator has already explored a narrower selection in E. Disclose any previously inspected cases.
2. **Identity graph.** Verify patient namespaces across labs and projects with approved links. Add exact duplicate and derivative checks, then a queue for suspected copies and inconsistent identifiers. A shared local patient number alone is insufficient. Unresolved cases must not enter the test set.
3. **Partition ledger.** Lock a single assignment per linked patient and study split family. Include both eyes, other views, visits and subsequent OCT. Test concurrent split creation and a new visit after locking. A later identity merge across partitions blocks affected release pending investigation.
4. **Sampling.** Support a fixed development/validation/test design or grouped cross-validation inside development plus locked test. Save sampling algorithm version, seed, fold membership, stratification targets, realised balance and shortages. Test that no patient is simultaneously training and validating in one run.
5. **Subsets.** Name and version nested work lists inside a frozen parent and partition. Enforce subset containment. Permit overlap within a partition. Detect duplicate requests for the same protocol and purpose. Allow a study lead to exclude prior exposures without equating a task ID with patient identity.
6. **Audit.** Produce intersections across patients, source families, prior releases and derivatives. Show split information only to authorised coordinators. Validate zero unexplained cross-partition overlaps and no holdout browsing by developers.

## G. Allocation and queue · .7

1. **Roster.** Adapt `grading_allocation/service.py` eligibility for the relevant project, labs, disease and protocol qualifications. Distinguish independent expert eligibility from reader eligibility. Show shortages without revealing image metadata to ineligible users.
2. **Read-only simulation.** Enter reader count per image, capacity, deadlines, batch size, masked repeats and washout. Allocate one complete questionnaire per reader and image. Never assign two primary seats to one reader. Balance workload and reader pairs subject to constraints. Show per-grader totals, deferred repeats and unallocated cases.
3. **Publish.** Recheck eligibility and all input versions in one bounded publish operation. Pin the allocation plan before scheduling. Protect against double-clicks, partial publication and withdrawn readers. Return the same run for an identical request.
4. **Queue.** List only the caller's due assignments. Resume an active draft ahead of acquiring a fresh one. Keep source grades, model scores, repeat status, split and other readers out of HTML, JSON, hidden fields, filenames and queue ordering hints.
5. **Reassign.** Retire an unstarted assignment with reason. Preserve unfinished work under its original author and start an isolated attempt for the replacement. Do not transfer answers. Recheck access on resume, media retrieval, save and submit.
6. **Reconcile.** Distinguish unique images, primary reads, pending repeats, completed repeats and expert decisions. Test uneven last batches, insufficient capacity, a dropped reader, two simultaneous claims and notification retries.

## H. Complete reading workbench · .8 and .22

1. **Viewer shell.** Reuse `templates/grading/_workbench_body.html`, `static/js/grading-viewer.js` and `static/js/feature-geometry-editor.js` where applicable. Mount once per image. Keep image transforms, brush state and undo outside the HTMX swap target. Teardown listeners on image transition. Verify no stale overlays on the next image.
2. **Gradability.** Implement yes, partial and no. Require a coded reason on the no branch and text for Other. Ensure a partial reader may omit an unavailable structure with reason. Test returning to an earlier answer after saving.
3. **Feature answers.** Render one labelled group per item. Do not preselect absent. Track applicability independently of completion. Highlight only validation failures after interaction or attempted submission. Preserve keyboard order, focus and error announcements using the modern web guidance skill at implementation time.
4. **Conditional marks.** A positive localisable item opens the configured tool. Save each box or stroke against the response ID and instance ID. Support editing, multiple instances, cancellation and deletion. A change to absent removes conflicting draft geometry from active export with audit history retained.
5. **PPA revision (.22).** Use two independent photographic subtype fields. Keep nasal and temporal answers distinct from subtype. Allow brush add/erase or one or more boxes, with a reason for indistinct margins. No shared boundary, disc dependency, crescent or annulus drawing. Verify alpha only, beta only, both, neither and ambiguous photographs. Preserve the actual geometry type. Never calculate PPA area or train a dense mask from these marks.
6. **Disc and cup.** Start with the existing polygon and brush primitives and separate layer controls. Flag protruding cup regions and invalid contours. Preserve a documented exception or send to expert review. No automatic clipping. Geometry refinements are in I.
7. **Vessels.** Define field, finest traceable branch rule, visible vessel mask, ignored regions and optionally artery/vein classes by protocol. Save and resume a multi-tile edit across tile edges. Empty, unassessable and not assigned must remain different.
8. **Overall class.** Require one photographic class or an ungradable reason. Keep computed ratios out of the independent decision if specified. Show optional confidence and comments. Reconcile applicable feature localisations, structure status and final class in the review page.
9. **Submit and advance.** Flush pending mutations, retain draft on failure and prevent submission during a stroke. The server reconstructs applicable requirements and rejects contradictory or missing responses. A duplicate request returns the same locked submission. Verify a second reader begins completely blank.

## I. Disc and cup refinement · .18 and .9

1. **Native geometry.** Store the editable path and the derived native mask. Define closed paths with anchors, segment type and control handles. Test source/display round trips across pan, rotation, resize, high DPI and zoom. Set geometric tolerances before round-trip tests.
2. **Review view.** Fit the disc and surrounding rim, provide full-image reset, thin contrasting outlines, independent layer visibility and clean-view hold. Lock the inactive layer. Keep a non-keyboard equivalent for each action.
3. **Draw.** Place points with a mouse, convert an ellipse to a path, or trace connected strokes with Apple Pencil. Preserve raw trace. Pen lift pauses. Preview smoothing and gap closure. Finger navigation must not extend a pen stroke. Handle cancellation, accidental touches and leaving the canvas.
4. **Refine.** Drag or nudge an anchor. Split a segment exactly to add a point without deforming it. Delete a point with a join preview. Bend a selected curve and switch between linked and independent handles. Verify adjacent notches survive.
5. **Replace an arc.** Choose endpoints, highlight the selected route, allow switching across the closure and straighten or retrace only that arc. Preview and cancel. One undo restores the entire previous geometry. Reject invalid crossings and collapsed contours. Verify the other layer is unchanged.
6. **Axis proposal.** On a complete disc contour fit the major direction in native coordinates. Clip to the boundary. Guard fragmented, near-round and degenerate masks. Test ellipses at known angles, including angles near 0° and 180°. Never present a stable measurement when orientation is indeterminate.
7. **Axis review.** Show accept, drag endpoints, reset and cannot assess. Persist the suggested and accepted endpoints, method, source mask revision and reader action. Reversing endpoints leaves the orientation unchanged. A disc edit invalidates confirmation. A cup-only edit does not. Record subjective tilt separately. No foveal landmark required.
8. **Usability gate.** Test desktop mouse and physical iPad with Pencil using approved material. Time successful review, correction and redraw separately. Confirm no loss of controls after HTMX swaps. Optional edge assistance and superpixels require independent comparison after manual drawing works.

## J. Concealed repeat reading · .10

1. **Policy.** Extend the concepts in `services/intra_rater_service.py`. Choose 0–100%, eligible primary images or primary tasks per reader, seed, optional strata, rounding rule and minimum interval from original submission. Store the denominator and exact sampled IDs. If using unique images choose at most one eligible task per sampled image under a documented rule.
2. **Schedule.** Sample without replacement from submitted primary work only. Keep sample identities in an access-restricted record. Delay eligibility to the end of washout, honour time zones for display and test the UTC boundary. Do not substitute a different grader. Record ineligible cases and report shortfalls.
3. **Issue.** Reuse identical pixels, questionnaire and instructions. Allocate an independent blank attempt using the ordinary reader queue. Suppress original ID references and any repeat flag from reader responses. Do not expose peer results through grading history or image navigation.
4. **Verify.** Exercise 0%, 100%, single-reader small batches, retries, revoked eligibility and an interrupted run. With 1,000 images each read by the same three readers, 10% repeats gives 3,000 primary and 300 repeat readings. Voting denominators stay at three. Prevent repeats of repeats.
5. **Pair.** Compare each repeat only with its originating primary assessment, before adjudication. Record missing pairs and actual intervals. Keep the expert decision private until repeat collection closes for affected readers.

## K. Agreement engine and expert workbench · .11 → .12

1. **Input manifest.** Resolve the primary submissions for one target and protocol revision. Freeze input revision IDs and matching-rule revision. Check completeness before proposing anything. Exclude repeats, superseded revisions and clinical AI results. Recompute idempotently when an input changes.
2. **Categorical disagreement.** Compare gradability, each applicable answer, subjective tilt and classification. Route all differences including 2:1 splits. A present/absent conflict takes priority over box matching. Preserve uncertain and cannot-assess states. Ignore no required item merely because most readers omitted it.
3. **Instances.** Group boxes by feature and use one-to-one matching with overlap, centre distance and scale. Validate tolerances by sign on calibration cases. A single large box cannot explain two small lesions. Unmatched objects, equivocal matches, incompatible PPA marks or different object counts go to the expert.
4. **Masks.** Rasterise on identical pixels, respect ignore regions, and calculate the number of valid readers per pixel. Retain vote fraction, proposed mask, ties and disputed perimeter. Show Dice and boundary distances for disc and cup, and connectivity gaps for vessels. Do not interpret an unobserved pixel as background. Test all-empty and all-ignored inputs.
5. **Orientation.** Calculate the smaller difference modulo 180°. Two axes at 179° and 1° disagree by 2°. Only compare accepted, assessable axes. Angular thresholds and tolerated mask distances come from approved calibration rules.
6. **Queue.** Wait for independent submission locks. Assign a non-conflicted expert by study scope. Prioritise required disputes and a seeded random sample of agreements. Display reader aliases, answers, image and overlaid contours. Implement next-discrepancy navigation without forcing re-entry of agreed items.
7. **Resolve.** Accept one reader's item, combine, adjust, redraw, reject or explicitly defer. Allow the disc from one reader and cup from another. Revalidate the pair and axis. For PPA preserve brush or box semantics. Capture reason, author, time, decision source and reviewed input revisions.
8. **Approve.** Prevent concurrent overwrites. Block unresolved required targets and stale references. A revised finding reopens only its dependent decisions and invalidates affected unpublished releases. An issued release remains immutable and can be superseded or withdrawn.

## L. Analysis, export and glaucoma pilot · .13 → .14

1. **Reliability.** Report primary inter-reader and paired repeat agreement independently. Include per-sign prevalence, confusion matrices, positive and negative agreement, appropriate kappa, matched and missed lesions, valid mask denominators, boundary distances, axis error and missingness. Include patient-clustered intervals and counts by site and camera where reporting is permitted.
2. **Reference manifest.** Materialise explicit approved target revision IDs, source variant digests, split and protocol revisions, terminology status and processing history. A partial release must say which targets it covers. The highest-role selection in `datasets/annotation_export.py` and grade-only joins in `project_export/stage_annotations.py` cannot determine the research reference.
3. **Package.** Start with a manifest, codebook, JSON responses, native masks and COCO geometry. Keep raw reader, repeat, proposal and approved reference layers distinguishable and separately authorised. Preserve absent, unassessable and unasked distinctions. Export sparse PPA localisation with an explicit representation flag. Never rasterise boxes as anatomical masks.
4. **Re-import test.** Load the release into a clean test fixture. Match item counts, patient groups, dimensions, checksums, mask pixels, axis endpoints, feature IDs and approved revision IDs. Reject altered pixels, omitted masks, stale decisions and cross-split exposure. Test access after job creation and at download.
5. **Pilot setup.** Select authorised development material across devices, sites and image quality. Include a repeat visit, alternate views, PPA marks, a faint cup, borderline quality, two close lesions and an ungradable case. Use separate reader calibration cases. Predefine reader qualifications, washout, thresholds, expert policy, endpoints and intended test population.
6. **Pilot execution.** First replay synthetic cases with two readers, a masked repeat and an expert. Then exercise the approved real pilot. Record completion times by section, lost edits, disagreements, redraws, repeat yield, unexpected denials and exclusion rates. Reconcile all queued and released counts. Stop on scope leaks, changed pixels, clinical side effects or silent loss of annotations.
7. **Scale decision.** Obtain study lead review of errors, criteria, codebook and export. Document changes as new protocol versions. Keep pilot material outside the final untouched evaluation. Do not use apparent model performance on the inspected gallery as a deployment gate.

## M. Deferred extensions with explicit entry conditions

- **.19 Magnetic contours.** After I, compare Livewire and intelligent scissors on the same approved disc/cup cases. Test independently adjustable threshold and search corridor, manual bypass and local re-snap. Measure crossing vessels, PPA, glare, correction time and undo rate. Never edit accepted segments without confirmation.
- **.20 Superpixels.** After I, prototype selectable granularity and region painting. Confirm granularity changes preserve already committed pixels. Compare boundary leakage and manual correction. Do not make these tools mandatory or use them to create implied dense PPA labels.
- **.16 AMD photography.** After L, change field to macula, load an AMD codebook and lesion tools, then repeat submission, repeats, expert review and export. Acceptance requires no disc, axis or glaucoma-only required answer.
- **.17 Glaucoma OCT.** After L, audit native study, series, volume, B-scan, spacing and orientation metadata. Separate screenshots from volume-capable data. Pin frames, require scan-specific quality, test layer ordering and export physical measurements only when calibrated. Prove linked eyes and visits remain in the same patient partition.

## Proposed API boundaries and test routes

All entries are proposed under `/api/annotation-studies`. Resolve the existing project policy on each operation. Prefer ordinary resources, with explicit commands where a state transition is irreversible.

| Surface | Request essentials | Response and failure test |
| --- | --- | --- |
| POST studies, GET study | Project, name, modality | Study DTO. No cross-lab discovery. |
| POST study candidate-previews | Typed predicate tree, cutoff, cursor, allowed source IDs | Counts, reason groups, version token and page. Detect stale preview. |
| POST study sets and subset versions | Parent, preview, media decisions, reasons | Frozen membership ID and digest. Reject outside-parent images. |
| PUT media quality revision | Expected version, focus, visibility, reason | Revision DTO. Preserve separate model output. |
| POST study partitions | Frame, method, seed, holdout criteria, grouping | Assignments and overlap report. Deny unresolved leakage. |
| POST protocol revisions and publication | Schema, codebook, conditions, tools | Immutable published revision or item-level errors. |
| POST run preview and publication | Frozen subset, revision, reader policy and repeats | Workload summary then run ID. Duplicate retry gives one run. |
| GET assignment, PUT draft, POST submission | Opaque assignment, revision, permitted answers and geometry references | Masked workspace and lock receipt. No peer answers. |
| POST review decisions and approvals | Input revision IDs, resolution and reason | Audited reference revision or conflict if stale. |
| POST releases, GET release status and files | Approved targets and scope | Job handle, manifest and authorised download. Recheck scope at execution and delivery. |

## Verification and safe rollout

Each change includes the smallest automated failing example first, the implementation and a passing proof. Test mixed permissions, invalid transport, stale revisions and legacy flows at the boundary they affect. Record exact commands and results in Beads. For a new test path, create it before selecting it.

| Area | Existing test anchors |
| --- | --- |
| Access and media | `tests/unit/datasets/test_dataset_authorization.py`, `tests/unit/authz/test_worker_reauthorization.py`, `tests/unit/grading/test_workbench_sources.py` |
| Selection | `tests/integration/analytics/test_dataset_curation_random.py`, `tests/integration/analytics/test_dataset_exclusivity.py`, `tests/integration/api/test_project_export_result_filters.py` |
| Protocol and geometry | `tests/unit/project_annotations/`, `tests/unit/utils/test_feature_geometry_contract.py`, `tests/integration/api/test_project_annotation_policy_html.py` |
| Reading | `tests/unit/grading/test_workbench_sessions.py`, `tests/unit/grading/test_workbench_submission.py`, `tests/unit/grading/test_workbench_annotations.py` |
| Allocation and repeats | `tests/unit/grading_allocation/`, `tests/unit/api/test_grading_allocations_api.py`, `tests/unit/services/test_intra_rater.py` |
| Release | `tests/unit/datasets/test_annotation_export.py`, `tests/unit/project_export/` |

Run DB tests from Compose against test-db. First verify web is already running. Do not restart or recreate web without approval. Never run the schema-resetting tests on the live database. Serialize DB test runs. Example targeted regression command for A follows.

```sh
docker compose ps
make test PYTEST_ARGS="tests/unit/datasets/test_dataset_authorization.py tests/unit/authz/test_worker_reauthorization.py tests/unit/grading/test_workbench_sources.py -q"
```

Use `make alembic-heads`, then `make alembic-revision m="..."` for each needed additive migration. Write explicit idempotent upgrade and downgrade bodies. Validate against test-db before live application. Never combine unrelated generated changes. Keep a data-preserving fallback for populated research records.

For every UI increment, test full render and direct partial render, browser back navigation, keyboard, focus, zoom, unsaved strokes, request ordering, cancelled uploads and denied access. Use existing JS and browser harnesses where appropriate. Test a physical iPad for claims about Pencil behaviour. Before a non-trivial implementation is declared complete, integrate all lanes, inspect the combined diff, run combined checks and obtain the required independent code-quality review.

Roll out to an explicitly enabled project with synthetic fixtures first. Keep legacy grading unchanged. To stop, disable new allocation, pause the relevant job types, preserve drafts and frozen releases, revoke downloads where needed and reconcile in-flight work. Do not roll back by deleting clinical records or research evidence.
