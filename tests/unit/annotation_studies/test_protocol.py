from dataclasses import FrozenInstanceError, replace

import pytest

from annotation_studies.protocol import AnswerOption, HasAnswer, InvalidAnswers, Question, SYNTHETIC_GLAUCOMA_V1


def test_gradability_branch_requires_reason_only_at_submission():
    protocol = SYNTHETIC_GLAUCOMA_V1
    draft = {"gradability": "ungradable"}
    assert protocol.validate_answers(draft) == draft
    with pytest.raises(InvalidAnswers) as missing:
        protocol.validate_answers(draft, complete=True)
    assert set(missing.value.errors) == {"ungradable_reasons"}

    draft["ungradable_reasons"] = ["exposure", "blur"]
    assert protocol.validate_answers(draft, complete=True)["ungradable_reasons"] == ["blur", "exposure"]
    with pytest.raises(FrozenInstanceError):
        protocol.questions[0].label = "Replacement"


def test_other_is_required_only_when_selected():
    protocol = SYNTHETIC_GLAUCOMA_V1
    answers = {"gradability": "ungradable", "ungradable_reasons": ["other"]}
    with pytest.raises(InvalidAnswers) as missing:
        protocol.validate_answers(answers, complete=True)
    assert set(missing.value.errors) == {"ungradable_other"}

    answers["ungradable_other"] = "  synthetic obstruction "
    assert protocol.validate_answers(answers, complete=True)["ungradable_other"] == "synthetic obstruction"
    answers["ungradable_reasons"] = ["blur"]
    with pytest.raises(InvalidAnswers) as inactive:
        protocol.validate_answers(answers)
    assert set(inactive.value.errors) == {"ungradable_other"}


def test_partial_to_ungradable_and_back_does_not_restore_answers():
    protocol = SYNTHETIC_GLAUCOMA_V1
    partial = {"gradability": "partial", "disc_assessability": "cannot_assess"}
    assert protocol.validate_answers(partial) == partial
    assert [question.id for question in protocol.visible_questions(partial)] == [
        "gradability", "disc_assessability",
    ]

    with pytest.raises(InvalidAnswers) as inactive:
        protocol.validate_answers({**partial, "gradability": "ungradable"})
    assert set(inactive.value.errors) == {"disc_assessability"}

    restored = protocol.validate_answers({"gradability": "partial"})
    assert restored == {"gradability": "partial"}
    assert protocol.visible_questions(restored) == protocol.visible_questions(partial)


@pytest.mark.parametrize("bad_value", ["blur", [], ["blur", "blur"], [None], [{}], ["unknown"]])
def test_rejects_invalid_multi_choice(bad_value):
    with pytest.raises(InvalidAnswers) as invalid:
        SYNTHETIC_GLAUCOMA_V1.validate_answers({
            "gradability": "ungradable",
            "ungradable_reasons": bad_value,
        })
    assert set(invalid.value.errors) == {"ungradable_reasons"}


@pytest.mark.parametrize(
    ("conditions", "message"),
    [
        ((HasAnswer("missing", "yes"),), "earlier question"),
        ((HasAnswer("child", "yes"),), "earlier question"),
        ((HasAnswer("parent", "missing"),), "unavailable option"),
        ((HasAnswer("notes", "yes"),), "unavailable option"),
        ((HasAnswer("parent", "present"), HasAnswer("parent", "absent")), "unreachable"),
    ],
)
def test_rejects_invalid_branch_definition(conditions, message):
    parent = Question("parent", "Finding", "single", (
        AnswerOption("present", "Present"),
        AnswerOption("absent", "Absent"),
    ))
    notes = Question("notes", "Notes", "text")
    child = Question("child", "Location", "text", visible_if=conditions)
    with pytest.raises(ValueError, match=message):
        replace(SYNTHETIC_GLAUCOMA_V1, questions=(parent, notes, child))


def test_present_to_absent_drops_localisation_question_and_rejects_old_payload():
    parent = Question("finding", "Finding", "single", (
        AnswerOption("present", "Present"),
        AnswerOption("absent", "Absent"),
    ))
    location = Question("location", "Location", "text", visible_if=(HasAnswer("finding", "present"),))
    protocol = replace(SYNTHETIC_GLAUCOMA_V1, questions=(parent, location))
    assert protocol.visible_questions({"finding": "present"}) == (parent, location)
    assert protocol.visible_questions({"finding": "absent"}) == (parent,)
    with pytest.raises(InvalidAnswers) as inactive:
        protocol.validate_answers({"finding": "absent", "location": "Left"})
    assert set(inactive.value.errors) == {"location"}

    impossible = Question(
        "impossible", "Impossible", "text",
        visible_if=(HasAnswer("finding", "absent"), HasAnswer("nested", "yes")),
    )
    nested = Question(
        "nested", "Nested", "single", (AnswerOption("yes", "Yes"),),
        visible_if=(HasAnswer("finding", "present"),),
    )
    with pytest.raises(ValueError, match="unreachable"):
        replace(protocol, questions=(parent, nested, impossible))


@pytest.mark.parametrize("text", ["bad\x00text", "\ud800"])
def test_rejects_text_that_cannot_be_stored_as_jsonb(text):
    with pytest.raises(InvalidAnswers) as invalid:
        SYNTHETIC_GLAUCOMA_V1.validate_answers({
            "gradability": "ungradable",
            "ungradable_reasons": ["other"],
            "ungradable_other": text,
        })
    assert set(invalid.value.errors) == {"ungradable_other"}
