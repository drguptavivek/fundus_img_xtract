"""The discrepancy-review Project filter offers Direct Image and Legacy ZIP."""
from uuid import uuid4

import pytest

from tests.helpers.factories import UserFactory


def _authenticate(client, user):
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True


@pytest.mark.parametrize("value", ["direct_image", "legacy_zip", "bogus"])
def test_page_renders_with_unassigned_project_filter(value, client, db_session, core_test_data):
    lab = db_session.merge(core_test_data["lab_unit"])
    reviewer = UserFactory.create_by_role(
        db_session,
        "discrepancy_reviewer",
        username=f"disc_unassigned_{uuid4().hex[:6]}",
        lab_units=[lab],
    )
    _authenticate(client, reviewer)
    # Without a disease the page redirects once, keeping the project filter, then renders.
    response = client.get(f"/review/discrepancy-review?project_id={value}", follow_redirects=True)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'value="direct_image"' in html and "Direct Image" in html
    assert 'value="legacy_zip"' in html and "Legacy ZIP" in html
    if value != "bogus":
        assert f'value="{value}" selected' in html
