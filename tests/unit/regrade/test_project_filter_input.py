import pytest

from regrade.dtos import CreateRegradeTasksInput
from regrade.errors import RegradeError


@pytest.mark.parametrize('value', [[], {}])
def test_malformed_project_filter_returns_validation_error(value):
    with pytest.raises(RegradeError) as error:
        CreateRegradeTasksInput.from_payload({'disease_id': 1, 'assigned_to_user_id': 2,
            'notes': 'Review cases', 'project_id': value})
    assert error.value.status_code == 400


@pytest.mark.parametrize('value', ['direct_image', 'legacy_zip'])
def test_unassigned_project_filter_keeps_source_and_no_project(value):
    command = CreateRegradeTasksInput.from_payload({'disease_id': 1, 'assigned_to_user_id': 2,
        'notes': 'Review cases', 'project_id': value})
    assert command.project_id is None
    assert command.filters['unassigned_source'] == value
