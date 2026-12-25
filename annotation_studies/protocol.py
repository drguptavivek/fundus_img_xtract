"""Frozen questionnaire definitions and answer validation for annotation studies."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from project_annotations.contracts import FeaturePolicyDTO

AnswerType = Literal["single", "multiple", "text"]
Answer = str | list[str]


@dataclass(frozen=True, slots=True)
class AnswerOption:
    id: str
    label: str


@dataclass(frozen=True, slots=True)
class HasAnswer:
    question_id: str
    option_id: str


@dataclass(frozen=True, slots=True)
class CodeBinding:
    scheme: str
    version: str
    code: str


@dataclass(frozen=True, slots=True)
class Question:
    id: str
    label: str
    response_type: AnswerType
    options: tuple[AnswerOption, ...] = ()
    required: bool = True
    visible_if: tuple[HasAnswer, ...] = ()
    max_choices: int = 1
    geometry: FeaturePolicyDTO | None = None
    code_bindings: tuple[CodeBinding, ...] = ()

    def clean(self, value: object) -> Answer:
        if self.response_type == "text":
            if not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise ValueError("Enter between 1 and 500 characters.")
            if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
                raise ValueError("Enter valid text.")
            return value.strip()

        option_ids = tuple(option.id for option in self.options)
        if self.response_type == "single":
            if not isinstance(value, str) or value not in option_ids:
                raise ValueError("Choose an available answer.")
            return value

        if (
            not isinstance(value, list)
            or not 1 <= len(value) <= self.max_choices
            or any(not isinstance(item, str) or item not in option_ids for item in value)
            or len(value) != len(set(value))
        ):
            raise ValueError("Choose distinct available answers.")
        return [option_id for option_id in option_ids if option_id in value]


class InvalidAnswers(ValueError):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("Invalid questionnaire answers.")
        self.errors = errors


@dataclass(frozen=True, slots=True)
class Protocol:
    version: str
    title: str
    instructions: str
    questions: tuple[Question, ...]

    def __post_init__(self) -> None:
        prior: dict[str, Question] = {}
        requirements: dict[str, set[HasAnswer]] = {}
        for question in self.questions:
            option_ids = {option.id for option in question.options}
            if not question.id or question.id in prior:
                raise ValueError(f"Invalid or duplicate question ID: {question.id}")
            if "" in option_ids or len(option_ids) != len(question.options):
                raise ValueError(f"Invalid or duplicate option ID: {question.id}")
            if question.response_type == "text":
                valid_cardinality = not option_ids and question.max_choices == 1
            elif question.response_type == "single":
                valid_cardinality = bool(option_ids) and question.max_choices == 1
            elif question.response_type == "multiple":
                valid_cardinality = 1 <= question.max_choices <= len(option_ids)
            else:
                valid_cardinality = False
            if not valid_cardinality:
                raise ValueError(f"Invalid response type or cardinality: {question.id}")

            conditions = set(question.visible_if)
            for condition in question.visible_if:
                target = prior.get(condition.question_id)
                if target is None:
                    raise ValueError(f"Branch must reference an earlier question: {question.id}")
                if condition.option_id not in {option.id for option in target.options}:
                    raise ValueError(f"Branch references an unavailable option: {question.id}")
                conditions.update(requirements[target.id])
            for target_id in {condition.question_id for condition in conditions}:
                if sum(condition.question_id == target_id for condition in conditions) > prior[target_id].max_choices:
                    raise ValueError(f"Question is unreachable: {question.id}")
            prior[question.id] = question
            requirements[question.id] = conditions

    def _evaluate(
        self, answers: Mapping[str, object], *, complete: bool = False
    ) -> tuple[tuple[Question, ...], dict[str, Answer], dict[str, str]]:
        available_ids = {question.id for question in self.questions}
        errors = {key: "Unknown question." for key in answers if key not in available_ids}
        visible = []
        cleaned: dict[str, Answer] = {}
        selected: set[HasAnswer] = set()
        for question in self.questions:
            if not all(condition in selected for condition in question.visible_if):
                if question.id in answers:
                    errors[question.id] = "This question is inactive."
                continue
            visible.append(question)
            if question.id not in answers:
                if complete and question.required:
                    errors[question.id] = "An answer is required."
                continue
            try:
                answer = question.clean(answers[question.id])
            except ValueError as exc:
                errors[question.id] = str(exc)
                continue
            cleaned[question.id] = answer
            if isinstance(answer, list):
                selected.update(HasAnswer(question.id, value) for value in answer)
            elif question.response_type == "single":
                selected.add(HasAnswer(question.id, answer))
        return tuple(visible), cleaned, errors

    def visible_questions(self, answers: Mapping[str, object]) -> tuple[Question, ...]:
        visible, _, _ = self._evaluate(answers)
        return visible

    def validate_answers(
        self, answers: Mapping[str, object], *, complete: bool = False
    ) -> dict[str, Answer]:
        """Validate a full replacement snapshot without restoring inactive answers."""
        _, cleaned, errors = self._evaluate(answers, complete=complete)
        if errors:
            raise InvalidAnswers(errors)
        return cleaned


SYNTHETIC_GLAUCOMA_V1 = Protocol(
    version="synthetic-glaucoma-v1",
    title="Synthetic glaucoma photograph questionnaire",
    instructions="Use a synthetic test photograph. Record its gradability and explain why it is ungradable.",
    questions=(
        Question(
            id="gradability",
            label="Can you grade this photograph?",
            response_type="single",
            options=(
                AnswerOption("gradable", "Gradable"),
                AnswerOption("partial", "Partially gradable"),
                AnswerOption("ungradable", "Ungradable"),
            ),
        ),
        Question(
            id="ungradable_reasons",
            label="Why is the photograph ungradable?",
            response_type="multiple",
            options=(
                AnswerOption("blur", "Blur"),
                AnswerOption("exposure", "Exposure"),
                AnswerOption("opacity", "Opacity"),
                AnswerOption("missing_field", "Missing field"),
                AnswerOption("artefact", "Artefact"),
                AnswerOption("wrong_image", "Wrong image"),
                AnswerOption("other", "Other"),
            ),
            max_choices=7,
            visible_if=(HasAnswer("gradability", "ungradable"),),
        ),
        Question(
            id="ungradable_other",
            label="Describe the other reason",
            response_type="text",
            visible_if=(HasAnswer("ungradable_reasons", "other"),),
        ),
        Question(
            id="disc_assessability",
            label="Can you assess the optic disc?",
            response_type="single",
            options=(
                AnswerOption("assessable", "Can assess"),
                AnswerOption("cannot_assess", "Cannot assess"),
            ),
            required=False,
            visible_if=(HasAnswer("gradability", "partial"),),
        ),
    ),
)
