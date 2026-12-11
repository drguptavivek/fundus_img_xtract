"""Remidio and WAI AI result filters for project EncounterSet exports.

Each filter classifies an encounter into mutually exclusive *categories*
(evaluated first-match in declaration order, which is also the manifest value)
and may offer *groups* that union several categories (for example "any refer").
Filters combine with AND, so each selected filter narrows the export.

Remidio (``remidio_*``): the Medios AI report from the Remidio API
(``remidio_reports.raw_json``, type ``mediosAIReport``) is preferred; encounters
without that API result fall back to the OCR'd report text
(``diabetic_retinopathy_reports``, ``amd_reports``, ``glaucoma_reports``),
matched on the leading phrase so OCR noise at the end is ignored.

- DR/AMD refer only when Remidio detects signs (lesion heatmaps). Image
  problems are warnings on any result: ``poor_quality`` is
  ``qualitySufficient=false`` or the OCR "Images insufficient ..." warning
  (AMD only counts "... DR and AMD screening"); ``missing_images`` is
  ``inputSufficient=false`` and exists only in API data.
- Glaucoma refers for signs (immediate / disc suspect), poor quality or a
  missing image; ``gmaResult.patientLevelResult`` maps one-to-one onto the
  OCR result text.

WAI (``wai_*``): Madhunetra DR/DME per-image results
(``encounter_ai_target_results``; the encounter takes its worst image) and the
WAI glaucoma model's AI grades (``grades.role_slot = 'ai'`` on glaucoma tasks).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from sqlalchemy import and_, case, exists, func, literal, or_, select

from models import (
    AMDReport,
    DiabeticRetinopathyReport,
    Disease,
    EncounterSetImage,
    GlaucomaReport,
    Grade,
    GradingTask,
    PatientEncounters,
    RemidioExam,
    RemidioReport,
)
from remote_inference.models import (
    EncounterAIImageResult,
    EncounterAIInferenceRun,
    EncounterAIOutputTarget,
    EncounterAITargetResult,
)

PE = PatientEncounters
NO_RESULT = "no_result"
_MEDIOS = "mediosAIReport"


@dataclass(frozen=True)
class FilterOption:
    value: str
    label: str


@dataclass(frozen=True)
class ResultFilter:
    key: str
    source: str
    label: str
    categories: tuple[FilterOption, ...]
    groups: tuple[tuple[FilterOption, tuple[str, ...]], ...]
    build: Callable[[], dict[str, Any]]

    @property
    def options(self) -> tuple[FilterOption, ...]:
        return tuple(group for group, _members in self.groups) + self.categories

    def label_for(self, category: str) -> str:
        for option in self.categories:
            if option.value == category:
                return option.label
        return "No result"


# ---------------------------------------------------------------- predicates

def _medios(*conditions):
    return exists().where(
        RemidioExam.patient_encounter_id == PE.id,
        RemidioReport.remidio_exam_id == RemidioExam.id,
        RemidioReport.report_type == _MEDIOS,
        *conditions,
    )


def _medios_value(result_key: str, field: str, value: str):
    return _medios(RemidioReport.raw_json[result_key][field].astext == value)


def _medios_has(result_key: str):
    return _medios(RemidioReport.raw_json.has_key(result_key))


def _ocr_result(model, *prefixes: str):
    text = func.lower(func.btrim(model.result))
    return exists().where(
        model.patient_encounter_id == PE.id, or_(*(text.like(f"{prefix}%") for prefix in prefixes))
    )


def _ocr_warning(model, *patterns: str):
    text = func.lower(model.qualitative_result)
    return exists().where(
        model.patient_encounter_id == PE.id, or_(*(text.like(pattern) for pattern in patterns))
    )


def _ocr_has(model):
    return exists().where(model.patient_encounter_id == PE.id)


def _remidio_warning(result_key: str, ocr_model, ocr_patterns):
    api_has = _medios_has(result_key)
    missing = _medios_value(result_key, "inputSufficient", "false")
    poor = or_(
        _medios_value(result_key, "qualitySufficient", "false"),
        and_(~api_has, _ocr_warning(ocr_model, *ocr_patterns)),
    )
    return {
        "missing_images": missing,
        "poor_quality": poor,
        "none": or_(api_has, _ocr_has(ocr_model)),
    }


def _remidio_dr():
    api_has = _medios_has("drResult")
    ocr_refer = _ocr_result(
        DiabeticRetinopathyReport, "signs of dr detected", "signs of dr or amd detected"
    )
    return {
        "signs_detected": or_(
            _medios_value("drResult", "suggestedRefer", "true"), and_(~api_has, ocr_refer)
        ),
        "no_signs": or_(api_has, _ocr_has(DiabeticRetinopathyReport)),
    }


def _remidio_amd():
    api_amd = _medios_value("amdResult", "suggestedRefer", "true")
    api_dr = _medios_value("drResult", "suggestedRefer", "true")
    ocr_dr_or_amd = _ocr_result(AMDReport, "signs of dr or amd detected")
    ocr_amd = _ocr_result(AMDReport, "signs of amd detected")
    return {
        "dr_or_amd": or_(and_(api_amd, api_dr), and_(~api_amd, ocr_dr_or_amd)),
        "amd_only": or_(and_(api_amd, ~api_dr), and_(~api_amd, ~ocr_dr_or_amd, ocr_amd)),
        "no_signs": or_(_medios_has("amdResult"), _ocr_has(AMDReport)),
    }


_GLAUCOMA_RESULTS = (
    ("immediate", "IMMEDIATE_REFER", ("referable glaucoma", "referable glacuoma")),
    ("disc_suspect", "SOFT_REFER", ("disc suspect",)),
    ("poor_quality", "UNGRADEABLE_REFER", ("quality insufficient",)),
    ("image_missing", "MISSING_REFER", ("image missing",)),
    ("no_refer", "NO_REFER", ("no referable glaucoma",)),
)


def _remidio_glaucoma():
    api_has = _medios_has("gmaResult")
    return {
        key: or_(
            _medios_value("gmaResult", "patientLevelResult", level),
            and_(~api_has, _ocr_result(GlaucomaReport, *prefixes)),
        )
        for key, level, prefixes in _GLAUCOMA_RESULTS
    }


def _remidio_glaucoma_warning():
    api_has = _medios_has("gmaResult")
    return {
        "missing_images": or_(
            _medios_value("gmaResult", "patientLevelResult", "MISSING_REFER"),
            _ocr_warning(GlaucomaReport, "%images missing%"),
            _ocr_result(GlaucomaReport, "image missing"),
        ),
        "poor_quality": or_(
            _medios_value("gmaResult", "patientLevelResult", "UNGRADEABLE_REFER"),
            _ocr_warning(GlaucomaReport, "%quality insufficient%"),
            _ocr_result(GlaucomaReport, "quality insufficient"),
        ),
        "none": or_(api_has, _ocr_has(GlaucomaReport)),
    }


def _wai_grade(target_key: str, *grades: str):
    return exists().where(
        EncounterAIInferenceRun.patient_encounter_id == PE.id,
        EncounterAIImageResult.run_id == EncounterAIInferenceRun.id,
        EncounterAITargetResult.image_result_id == EncounterAIImageResult.id,
        EncounterAIOutputTarget.id == EncounterAITargetResult.output_target_id,
        EncounterAIOutputTarget.target_key == target_key,
        func.lower(EncounterAITargetResult.mapped_grade).in_([grade.lower() for grade in grades]),
    )


def _wai_dr():
    return {
        "pdr": _wai_grade("dr", "PDR"),
        "severe_npdr": _wai_grade("dr", "Severe NPDR"),
        "moderate_npdr": _wai_grade("dr", "Moderate NPDR"),
        "mild_dr": _wai_grade("dr", "Mild DR"),
        "no_dr": _wai_grade("dr", "No DR"),
        "not_gradable": _wai_grade("dr", "Not Gradable"),
    }


def _wai_dme():
    return {
        "dme_present": _wai_grade("dme", "DME Present"),
        "no_dme": _wai_grade("dme", "No DME"),
        "not_gradable": _wai_grade("dme", "Not Gradable"),
    }


def _ai_glaucoma_grade(*names: str):
    task_encounter_id = func.coalesce(
        GradingTask.patient_encounter_id,
        select(EncounterSetImage.patient_encounter_id)
        .where(EncounterSetImage.id == GradingTask.encounter_set_image_id)
        .scalar_subquery(),
    )
    return exists().where(
        Grade.task_id == GradingTask.id,
        Grade.role_slot == "ai",
        Disease.id == GradingTask.disease_id,
        func.lower(Disease.name) == "glaucoma",
        func.lower(Grade.grade_name).in_([name.lower() for name in names]),
        task_encounter_id == PE.id,
    )


def _wai_glaucoma():
    return {
        "glaucoma": _ai_glaucoma_grade("Glaucoma"),
        "suspect": _ai_glaucoma_grade("Suspect"),
        "normal": _ai_glaucoma_grade("Normal"),
    }


_WARNING_CATEGORIES = (
    FilterOption("missing_images", "Missing / insufficient images"),
    FilterOption("poor_quality", "Poor image quality"),
    FilterOption("none", "No image warning"),
)

RESULT_FILTERS: tuple[ResultFilter, ...] = (
    ResultFilter(
        "remidio_dr", "Remidio", "DR result",
        (FilterOption("signs_detected", "Refer: signs of DR detected"), FilterOption("no_signs", "No signs of DR")),
        (), _remidio_dr,
    ),
    ResultFilter(
        "remidio_dr_warning", "Remidio", "DR image warning", _WARNING_CATEGORIES, (),
        lambda: _remidio_warning("drResult", DiabeticRetinopathyReport, ("%insufficient%",)),
    ),
    ResultFilter(
        "remidio_amd", "Remidio", "AMD result",
        (
            FilterOption("dr_or_amd", "Refer: signs of DR or AMD detected"),
            FilterOption("amd_only", "Refer: signs of AMD detected"),
            FilterOption("no_signs", "No signs of AMD"),
        ),
        ((FilterOption("refer", "Any AMD refer"), ("dr_or_amd", "amd_only")),),
        _remidio_amd,
    ),
    ResultFilter(
        "remidio_amd_warning", "Remidio", "AMD image warning", _WARNING_CATEGORIES, (),
        lambda: _remidio_warning("amdResult", AMDReport, ("%insufficient%dr and amd%",)),
    ),
    ResultFilter(
        "remidio_glaucoma", "Remidio", "Glaucoma result",
        (
            FilterOption("immediate", "Refer: referable glaucoma (immediate)"),
            FilterOption("disc_suspect", "Refer: disc suspect (high vCDR)"),
            FilterOption("poor_quality", "Refer: quality insufficient"),
            FilterOption("image_missing", "Refer: image missing"),
            FilterOption("no_refer", "No referable glaucoma"),
        ),
        (
            (FilterOption("refer", "Any glaucoma refer"),
             ("immediate", "disc_suspect", "poor_quality", "image_missing")),
            (FilterOption("signs_detected", "Refer for signs (immediate or disc suspect)"),
             ("immediate", "disc_suspect")),
        ),
        _remidio_glaucoma,
    ),
    ResultFilter(
        "remidio_glaucoma_warning", "Remidio", "Glaucoma image warning", _WARNING_CATEGORIES, (),
        _remidio_glaucoma_warning,
    ),
    ResultFilter(
        "wai_dr", "WAI", "Madhunetra DR (worst image)",
        (
            FilterOption("pdr", "PDR"),
            FilterOption("severe_npdr", "Severe NPDR"),
            FilterOption("moderate_npdr", "Moderate NPDR"),
            FilterOption("mild_dr", "Mild DR"),
            FilterOption("no_dr", "No DR"),
            FilterOption("not_gradable", "Not gradable"),
        ),
        (
            (FilterOption("any_dr", "Any DR (mild or worse)"),
             ("pdr", "severe_npdr", "moderate_npdr", "mild_dr")),
            (FilterOption("referable", "Referable DR (moderate or worse)"),
             ("pdr", "severe_npdr", "moderate_npdr")),
            (FilterOption("severe_or_pdr", "Severe NPDR or PDR"), ("pdr", "severe_npdr")),
        ),
        _wai_dr,
    ),
    ResultFilter(
        "wai_dme", "WAI", "Madhunetra DME (worst image)",
        (
            FilterOption("dme_present", "DME present"),
            FilterOption("no_dme", "No DME"),
            FilterOption("not_gradable", "Not gradable"),
        ),
        (), _wai_dme,
    ),
    ResultFilter(
        "wai_glaucoma", "WAI", "Glaucoma AI (worst image)",
        (
            FilterOption("glaucoma", "Glaucoma"),
            FilterOption("suspect", "Suspect"),
            FilterOption("normal", "Normal"),
        ),
        (), _wai_glaucoma,
    ),
)
_BY_KEY = {item.key: item for item in RESULT_FILTERS}
FILTER_KEYS = tuple(_BY_KEY)


# ---------------------------------------------------------------- public API

def parse_result_filters(values: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """Validate ``{filter_key: option}`` input; ``all``/blank entries are dropped."""
    selected = []
    for item in RESULT_FILTERS:
        value = str(values.get(item.key) or "all").strip()
        if value == "all":
            continue
        if value not in {option.value for option in item.options}:
            raise ValueError(f"Invalid {item.key} filter.")
        selected.append((item.key, value))
    return tuple(selected)


def _category_cases(item: ResultFilter, predicates: dict[str, Any]):
    """First-match category expression: earlier categories win (worst first)."""
    return [(predicates[option.value], option.value) for option in item.categories]


def _category_condition(item: ResultFilter, predicates: dict[str, Any], categories: tuple[str, ...]):
    expression = case(*_category_cases(item, predicates), else_=literal(NO_RESULT))
    return expression.in_(categories)


def result_filter_conditions(selected: tuple[tuple[str, str], ...]) -> list:
    """SQL predicates on ``PatientEncounters`` for the selected filters."""
    conditions = []
    for key, value in selected:
        item = _BY_KEY[key]
        groups = dict((group.value, members) for group, members in item.groups)
        categories = groups.get(value, (value,))
        conditions.append(_category_condition(item, item.build(), tuple(categories)))
    return conditions


def encounter_result_categories(db, encounter_ids: list[int]) -> dict[int, dict[str, str]]:
    """Per-encounter category for every filter (``no_result`` when the source has none)."""
    if not encounter_ids:
        return {}
    columns = [
        case(*_category_cases(item, item.build()), else_=literal(NO_RESULT)).label(item.key)
        for item in RESULT_FILTERS
    ]
    rows = db.execute(select(PE.id, *columns).where(PE.id.in_(encounter_ids))).all()
    return {row[0]: dict(zip(FILTER_KEYS, row[1:])) for row in rows}


def result_filter_label(key: str, category: str) -> str:
    return _BY_KEY[key].label_for(category)


def result_filter_choices() -> tuple[dict[str, Any], ...]:
    """Template/API description of every filter and its options."""
    return tuple(
        {
            "key": item.key,
            "source": item.source,
            "label": item.label,
            "options": [{"value": option.value, "label": option.label} for option in item.options],
        }
        for item in RESULT_FILTERS
    )
