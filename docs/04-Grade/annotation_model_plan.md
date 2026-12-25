# Fundus image models and fine-tuning plan

Companion to the [annotation study build sequence](annotation_studies_implementation.md). CPU-only deployment on **native Linux AMD64** is required. Keep training offline and inference independently switchable. The existing manual reading path must work with no weights installed. A research result cannot silently change an assignment, screening denominator, clinical grade or reference annotation.

## Three outputs, three separate tests

| Output | First model or comparison | What it must answer | What it must not imply |
| --- | --- | --- | --- |
| Focus | Interior-only deterministic baseline, then ResNet-18 and compact alternatives | Global and disc focus, uncertainty and best capture among views | A well-exposed image is sharp, or sharp means gradable for every task |
| Optic disc (OD) capture | Disc centre heatmap or small U-Net with visibility and field heads | Is the disc visible, complete and centred for the requested field? | Any photo with a detected disc is a disc-centred capture |
| OD and peripapillary localisation | U-Net with ResNet or lightweight encoder, separate feature heads | Where are disc, cup, vessels and supported local signs? | A disease label, saliency map or box is an anatomical mask |

Keep focus, exposure, field coverage and presence of local lesions independently reportable. A quality failure can trigger human review even when another output is high confidence.

## N. Checkpoint and source register · .24

1. Create a local source record for every release. Store canonical URL, redistribution URL, version, retrieval date, checksum, native labels, source population, device, known exclusions, official partitions, patient grouping and publications. Record provenance of every mirror and track any missing labels.
2. Record code licence, model checkpoint terms, upstream training data terms, local use approval and derivative redistribution rights separately. Prefer MIT where it covers the intended component. A code licence alone does not license a checkpoint. Mark unclear sources on hold for training. Keep credentials, images, masks, embeddings and weights out of Git and container build contexts.
3. For each installed distribution, compare the private folder's `index.csv` and `members.csv` with the release description. Inspect archives before ingestion. Reject incomplete transfers, broken pairs, path traversal, unsafe links and unsupported formats. Keep read-only originals. Verify compressed integrity and versioned checksums. A verified file is not a reviewed annotation.
4. Pin each candidate checkpoint, preprocessing and output contract. Test a synthetic image and then authorised examples in an isolated offline environment before writing adapters. Do not execute arbitrary repository code or untrusted checkpoint objects in the worker. Produce a retained, rejected or held decision with evidence.
5. Compare a published checkpoint without local updates, a conventional ImageNet-initialised baseline and a locally fine-tuned candidate on the same evaluation patients. Reuse a model only when task match, terms, measured runtime and quality all support it.

| Candidate | First experiment | Decision constraint |
| --- | --- | --- |
| [Berens Lab fundus image toolbox](https://github.com/berenslab/fundus_image_toolbox) | Compare OD/fovea coordinates and gradability. Measure single-model costs separately from the ensemble. | MIT repository. Confirm exact weights and licence. Binary gradability cannot provide four focus grades. |
| [FundusPosNet](https://github.com/bhargav-jb/FundusPosNet) | Compare landmark heatmaps and coordinate errors. | MIT repository. Confirm referenced external assets are available and usable. Test absent-disc cases separately. |
| [Optic nerve CNN](https://github.com/seva100/optic-nerve-cnn) | Evaluate released disc and cup models as historical baselines. | MIT software. Check weight provenance, legacy dependencies and conversion parity. |
| [Segmentation Models PyTorch](https://github.com/qubvel-org/segmentation_models.pytorch) | Train a U-Net with ResNet-18 encoder and one small mobile encoder using the same patient split. | MIT implementation. Check encoder terms separately. Export a tested inference graph without a training stack in Celery. |
| [RETFound CFP](https://huggingface.co/YukunZhou/RETFound_mae_natureCFP) | Freeze the encoder, fit a lightweight readout, then compare selective fine-tuning or permitted distillation. | Gated CC BY-NC 4.0 checkpoint. Keep research use and derivative rights explicit. No presumption of production suitability. Use a separate checkpoint for OCT. |
| [RepViT](https://github.com/THU-MIG/RepViT) and [MobileCLIP2-S0](https://huggingface.co/apple/MobileCLIP2-S0) | Compare small image encoders if simple baselines are inadequate. | A general image-text model needs local validation. Check model-specific terms. No runtime text generation required. |

## O. Harmonise the data · .25

Start with one approved dataset per target and a tiny fixture per adapter. Validate the label meaning before pooling cohorts. Keep the original release ID even after deduplication.

| Source or supplied reference | Usable signal to investigate | First check |
| --- | --- | --- |
| [HRF](https://www5.cs.fau.de/indexbbb3.html?L=&id=1531&type=98) | 18 paired quality retakes, separate vessel references and disc centre/radius data | Rank the same-eye images as pairs. Do not mix the quality pairs with the vessel cohort. |
| [BRSET](https://physionet.org/content/brazilian-ophthalmological/1.0.2/) and [EyeQ](https://github.com/HzFu/EyeQ) | BRSET focus, illumination, field and artefacts. EyeQ general quality. | BRSET requires credentialed access. Keep adequacy distinct from ordinal focus. Audit EyePACS overlap. |
| [IDRiD](https://idrid.grand-challenge.org/Data/) and [Zenodo redistribution](https://zenodo.org/records/17219542) | Disc and fovea landmarks, segmentation and disease grading in separate files | Match image IDs across packages A, B and C. Validate landmark axes, scale and field. Never count repeated images as separate patients. |
| [PAPILA](https://www.nature.com/articles/s41597-022-01388-1), ref 28 | Paired eyes, disc and cup tracings from two experts | Expect 488 source photographs of 244 people. Exclude pre-rendered contours as inputs. Preserve independent expert labels. |
| [Drishti-GS](https://cvit.iiit.ac.in/projects/mip/drishti-gs/mip-dataset2/Home.php) | Disc, cup and potentially notching | Verify the local mirror against the original 50/51 split. Check which expert annotations and notch labels are actually included. |
| [RIM-ONE DL](https://github.com/miag-ull/rim-one-dl) and [Jain collection](https://www.kaggle.com/datasets/arnavjain1/glaucoma-datasets), ref 27 | Disc/cup and diagnostic comparison | Track ORIGA, REFUGE and G1020 separately in the combined archive. Identify crops and duplicates before using them for centring. |
| [DRIVE](https://drive.grand-challenge.org/DRIVE/), [STARE](https://cecas.clemson.edu/~ahoover/stare/probing/), [CHASE_DB1](https://researchinnovation.kingston.ac.uk/en/datasets/chasedb1-retinal-vessel-reference-dataset-4/) and HRF, refs 29–32 | Vessels, fields and observer variation | Separate FOV and vessel masks. Keep paired eyes together. CHASE has 28 images and two observer masks each. Preserve observer identity and original test restrictions. |
| [Fundus-AVSeg v2](https://doi.org/10.6084/m9.figshare.27938034.v2), ref 25 | Arteries, veins, crossings, uncertain vessels and image quality | Validate palette and ignore labels. Do not turn uncertain vessels into background. |
| [Figshare 16986166 v1](https://doi.org/10.6084/m9.figshare.16986166.v1), ref 22 | Aggregated disease images | Includes DRIVE and STARE. Exclude from independent testing unless upstream identity and independence are established. |
| [Bajwa Hospital v3](https://data.mendeley.com/datasets/rgwpd4m785/3) and [Eye Disease Image Dataset](https://data.mendeley.com/datasets/s9bfhswzjb/1), refs 24 and 26 | Potential classification data | Confirm retinal modality and acquisition provenance first. Keep augmented copies in the original group. No dense targets assumed. |

1. Emit one row per source image and one per annotation instance. Retain source ID, patient grouping confidence, eye, centre coordinates, native size, annotation type, class, observer and ignore rules. Keep missing, withheld and negative separate.
2. Decode one example for each format. Verify overlay on original pixels and inverse mapping after resize, crop, pad and flip. Use label-preserving interpolation for masks. Test left and right, non-square frames and fractional landmark centres.
3. Match byte duplicates, normalized-image duplicates, overlays, crops, repeat visits and near copies. Retain provenance for each appearance. Quarantine unresolved collisions. Track external model pretraining overlap explicitly. Do not claim independent validation on a known pretraining source.
4. Build patient-grouped public training and validation manifests respecting official test partitions. Make local development, local calibration and locked local evaluation disjoint. Keep the already inspected gallery and its derivatives outside the independent test set. Split before augmentation.
5. Make a coverage matrix by site, camera, field, illumination, pathology and quality. Decide where local labels are needed. Collect independent labels through the same research workflow. Lock definitions, primary endpoints, acceptable error limits and sample size rationale before evaluating any held-out data.

## P. Blur and best-view selection · i88v → .15

1. Pair HRF good and poor images by subject. Confirm one pair per eye and no unpaired rows. Compare raw and field-masked metrics for each pair. Report correct order, reversals, ties and unavailable results. Use the 18 pairs as a feasibility check, never a sole validation set.
2. Reproduce the local deterministic baseline with fixed analysis scale, a measured retinal mask and a buffer covering the smoothing support. Exclude borders, text, editing seams and saturated regions. Test an artificial sharp border on an otherwise blurred frame. Vary border brightness while holding retinal pixels fixed. Abstain on insufficient interior area.
3. Separate original and illumination-normalised features, vessel-edge coherence and noise. Keep raw scores, not only sample percentiles. Assess sensitivity to compression, dark fields, tessellation, glare, opacity and sharp periphery with a blurred disc.
4. Train a simple ordinal focus model against independent human labels. Compare global crops, predicted disc crops and both. Use masked losses for missing regional labels. Natural blur is the target. Synthetic blur is an augmentation or diagnostic check only.
5. Compare frozen RETFound features, compact transfer models and the deterministic baseline under identical splits and preprocessing. Choose using validation patients. Calibrate sharp-only and sharp-plus-slight operating points, abstention and overrides independently.
6. On the locked cohort measure severe blur admitted per severely blurred image, contamination among selected images, usable views lost, selection agreement per eye, review workload and patient-clustered uncertainty by camera. Report the end-to-end effect of incorrect OD crops separately.

## Q. Capture centring · .26

1. Audit `remidio_api_integration/mapper.py` fields for disc presence, quality, ROI coordinates, variant, field, crop and montage. Confirm whether ROI coordinates are a centre or an origin and whether they are normalized. Compare mapped points on authorised samples. Use metadata as competing evidence.
2. Label intended field separately from actual disc location. Include full, partial, absent, uncertain and ungradable discs. A macula-centred view can be technically correct while unsuitable for a disc protocol. Do not force a centre prediction on negative frames.
3. Compare a direct landmark model with the centre of a detector or mask. Map predictions back to native coordinates. Derive the retinal field centre from the valid view, excluding black padding. Store x/y offset divided by the field radius or corresponding half-widths, visible margin and confidence. Record the definition and abstain for unreliable geometry.
4. Let a protocol define acceptable off-centre distance and required surrounding coverage using calibrated validation data. A partial disc may fail despite a high focus score. Return a ranked eligible list, reasons and a manual resolution option.
5. Report presence/absence, clipped-disc errors, localisation error in pixels and disc diameters where valid, centring agreement, and top-view agreement. Include actual off-centre, edge-clipped, missing-disc, mirrored and multiple-field cases.

## R. Disc, cup and surrounding features · .27

1. Start with native references and a padded disc crop preserving peripapillary context. Store the full-image transform. Train a disc and cup baseline using separate nested targets. Explicitly distinguish a full disc mask from a rim-only label. Preserve annotator disagreement.
2. Compare U-Net encoders, a published checkpoint and an optional transformer on the same split. Compare full-frame and cropped inputs. Evaluate once with reference crops and separately with predicted crops. Count missing detections in end-to-end results.
3. Add vessel segmentation as a separate target. Use valid fields, explicit crossing rules and ignored pixels. Evaluate continuity and sensitivity to thin branches in addition to overlap.
4. Add a local sign only after checking available supervision. Train classification from presence answers, localisation from boxes, and partial-label methods from strokes with unmarked regions ignored. For alpha and beta PPA use only the new brush or box representation. A classification heatmap does not create a lesion mask. Record unlocalisable diffuse signs as such.
5. Measure per-structure Dice and boundary distance, CDR error with fixed measurement convention, lesion-level precision/recall and matched box overlap. For sparse strokes, use independently reviewed localisation or compatible point-based assessment. No dense Dice claim without dense references.
6. Preserve natural reading independence. Default queues suppress AI prefill and localisation overlays. Any later assisted-reading study gets a separate protocol, explicit exposure flags and a comparison group.

## S. CPU gates, integration and rollback · .15 and .28

1. Record source commit, exact weight digest, preprocess and label versions, split manifest, seed, environment, model card and limitations. The accepted RETFound colour checkpoint is a candidate teacher. Verify conversion, licence and intended use independently of access.
2. Compare native FP32 predictions with the exported CPU graph on a versioned fixture set. Evaluate INT8 only after FP32 parity. Check coordinates, calibration, abstention and subgroup changes. Verify the model can start without internet or a GPU on Linux AMD64 without mandatory AVX-512.
3. Measure image read, decode, preprocessing, inference, postprocessing and write time separately. Record cold start, warm p50/p95, throughput, peak incremental RSS and queue impact across worker concurrency. Initial ambitions for the focus model are 100 ms per image, 150 MB incremental memory and 30 MB weights. These are proposed targets, not measured performance or hard limits for segmentation.
4. Check existing `remote_inference/models.py` and `services/wadhwani_glaucoma_inference.py` for reusable lineage and storage patterns. Keep research results independent of clinical grade writes. Cache per approved content digest, variant, region, model, preprocessing and calibration. Load an approved model once per worker child. Keep bounded concurrency and an explicit CPU thread budget.
5. Run shadow inference only. Compare with masked readers. A missing model, exhausted retry, unsupported camera or changed source produces pending/manual review, never a negative. Exercise replay, duplicate job delivery, source revocation and partial result recovery.
6. Enable each output separately per approved study after review. Log version, decision and override reason. Monitor site and camera shifts. Roll back by disabling an output, preserving historical results and reverting to manual selection. Model updates never silently reassign readers or move subjects between partitions.

## Reading list supplied for study design

- [Cen et al., ref 19](https://doi.org/10.1038/s41467-021-25138-w) and [Sharma et al., ref 39](https://doi.org/10.1038/s41746-025-01473-w) inform the distinction between broad screening and separate component models. [Bazi et al., ref 38](https://doi.org/10.1016/j.bspc.2023.105915) motivates the whole-image versus disc-crop transformer comparison.
- [Venkatesh et al., ref 20](https://doi.org/10.1016/j.survophthal.2025.09.001) and [Yan et al., ref 21](https://doi.org/10.1038/s41598-018-29009-1) inform the tessellation rubric. Keep this finding separate from poor focus.
- [Kiefer et al., ref 23](https://doi.org/10.1145/3603765.3603779) is a source-discovery catalogue. [Grad-CAM, ref 34](https://doi.org/10.1109/ICCV.2017.74) is an explanation method. Neither supplies ground-truth boxes. The supplied lung cancer paper (ref 33) is outside the retinal dataset shortlist.
- Vessel source papers are [Staal et al.](https://doi.org/10.1109/TMI.2004.825627), [Hoover et al.](https://doi.org/10.1109/42.845178), [Fraz et al.](https://doi.org/10.1109/TBME.2012.2205687) and [Budai et al.](https://doi.org/10.1155/2013/154860). Verify the licence of each actual dataset release rather than inferring it from the paper.
