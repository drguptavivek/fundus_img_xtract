from types import SimpleNamespace

import pytest

from remote_inference.legacy_zip.images import select_images


def encounter(lab=7,hospital=9,image_lab=7,image_hospital=None):
    image=SimpleNamespace(id=1,uuid='image-1',project_id=None,lab_unit_id=image_lab,hospital_id=image_hospital,eye_side='right',filename='image.jpg',is_not_gradable=False)
    return SimpleNamespace(encounter_verified_status='verified',zip_file_id=1,project_id=None,is_set_based=False,lab_unit_id=lab,lab_unit=SimpleNamespace(hospital_id=hospital) if lab else None,encounter_files=[image])


@pytest.mark.parametrize('image_lab,image_hospital',[(7,None),(None,None),(None,9),(7,9)])
def test_nullable_legacy_image_scope_inherits_authorized_parent(image_lab,image_hospital):
    images,issues=select_images(encounter(image_lab=image_lab,image_hospital=image_hospital))
    assert len(images)==1 and not issues


@pytest.mark.parametrize('kwargs',[{'image_lab':8},{'image_hospital':10},{'lab':None},{'hospital':None}])
def test_explicit_scope_conflicts_or_incomplete_parent_still_fail(kwargs):
    _,issues=select_images(encounter(**kwargs))
    assert any('lineage' in issue for issue in issues)


def test_present_images_with_missing_labels_are_not_reported_as_missing_files():
    e = encounter()
    e.encounter_files[0].eye_side = None
    images, issues = select_images(e)
    assert not images
    assert 'No fundus images have a clear OD/OS label.' in issues
    assert 'No supported fundus images are present.' not in issues


def test_manual_batch_accepts100_and_rejects101():
    from remote_inference.legacy_zip.service import ManualSelection, LegacyError
    selection = ManualSelection.parse({'encounter_ids': list(range(1, 101)), 'workflows': ['dr_dme']})
    assert len(selection.encounter_ids) == 100
    with pytest.raises(LegacyError, match='1–100'):
        ManualSelection.parse({'encounter_ids': list(range(1, 102)), 'workflows': ['dr_dme']})
