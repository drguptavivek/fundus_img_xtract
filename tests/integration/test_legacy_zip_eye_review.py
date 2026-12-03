"""Ambiguous-eye queue links to a scoped, functional legacy verification workflow."""
from contextlib import contextmanager

import pytest
from sqlalchemy import select

from models import LabUnit
from remote_inference.legacy_zip import service
from tests.integration.test_legacy_zip_wai import legacy  # noqa: F401
from verify_remedio.access import classical_verification_files


@pytest.mark.parametrize('label',['cannot_tell',None,'','OU'])
def test_ambiguous_filter_counts_images_and_links_to_verification(legacy,auth_client_factory,label):
    legacy.image.eye_side=label
    legacy.image.hospital_id=None
    legacy.db.flush()
    client=auth_client_factory(legacy.user)
    response=client.get('/api/remote-inference/legacy-zips/candidates?laterality=ambiguous')
    assert response.status_code==200
    assert response.json['total']==1
    row=response.json['rows'][0]
    assert row['id']==legacy.encounter.id and row['ambiguous_image_count']==1
    assert row['verify_url']==f'/verify_remedio/edit/{legacy.encounter.id}'
    assert not row['workflows']['dr_dme']['eligible']
    assert not row['workflows']['glaucoma']['eligible']


@pytest.mark.parametrize('label',['right','left','OD',' os ','RIGHT_EYE','left eye'])
def test_known_eye_aliases_are_not_in_ambiguous_queue(legacy,label):
    legacy.image.eye_side=label;legacy.db.flush()
    page=service.list_candidates(legacy.user.id,service.Filters(laterality='ambiguous'))
    assert page.total==0 and not page.rows


def test_review_null_hospital_image_set_os_and_leave_ambiguous_queue(legacy,auth_client_factory,monkeypatch):
    from utils import utilsImgServe
    legacy.image.eye_side='cannot_tell';legacy.image.hospital_id=None
    legacy.db.flush()
    @contextmanager
    def transaction():
        yield legacy.db
    monkeypatch.setattr(utilsImgServe,'transaction_scope',transaction)
    monkeypatch.setattr(utilsImgServe,'IMAGE_DIR',legacy.folder.parent)
    client=auth_client_factory(legacy.user)
    listing=client.get('/api/remote-inference/legacy-zips/candidates?laterality=ambiguous')
    url=listing.json['rows'][0]['verify_url']
    page=client.get(url)
    assert page.status_code==200
    assert b'OD (Right)' in page.data and b'OS (Left)' in page.data
    assert f'name="ef_id" value="{legacy.image.id}"'.encode() in page.data
    partial=client.get(f'{url}/viewer/{legacy.image.id}')
    assert partial.status_code==200 and b'csrf_token' in partial.data
    media=client.get(f'/media/img/{legacy.image.uuid}')
    assert media.status_code==200 and media.content_type.startswith('image/')
    updated=client.post(f'{url}/mark_eye',data={'ef_id':legacy.image.id,'side':'left'},headers={'X-Requested-With':'XMLHttpRequest','Accept':'application/json'})
    assert updated.status_code==200 and updated.json['ok']
    legacy.db.refresh(legacy.image)
    assert legacy.image.eye_side=='left' and legacy.image.centering=='cannot_tell'
    assert legacy.image.hospital_id is None
    assert legacy.encounter.encounter_verified_status=='verified'
    after=client.get('/api/remote-inference/legacy-zips/candidates?laterality=ambiguous')
    assert after.json['total']==0
    assert not legacy.queued  # Correcting an eye never queues inference.


def test_review_does_not_admit_conflicting_image_hospital_or_other_project(legacy,auth_client_factory,core_test_data):
    other=legacy.db.merge(core_test_data['lab_b1'])
    legacy.image.hospital_id=other.hospital_id
    legacy.db.flush()
    client=auth_client_factory(legacy.user)
    visible=classical_verification_files(legacy.db,legacy.db.query(type(legacy.image)),legacy.user).filter_by(id=legacy.image.id).first()
    assert visible is None
    response=client.post(f'/verify_remedio/edit/{legacy.encounter.id}/mark_eye',data={'ef_id':legacy.image.id,'side':'left'},headers={'Accept':'application/json'})
    assert response.status_code==404
    assert legacy.image.eye_side=='right'


def test_non_zip_missing_hospital_is_not_admitted_by_legacy_fallback(legacy):
    legacy.encounter.zip_file_id=None
    legacy.image.hospital_id=None
    legacy.db.flush()
    assert classical_verification_files(legacy.db,legacy.db.query(type(legacy.image)),legacy.user).filter_by(id=legacy.image.id).first() is None


def test_laterality_filter_validation_and_page_control(legacy,auth_client_factory):
    client=auth_client_factory(legacy.user)
    assert client.get('/api/remote-inference/legacy-zips/candidates?laterality=invalid').status_code==400
    page=client.get('/uploads/legacy-zips/wadhwani_inference?laterality=ambiguous')
    assert page.status_code==200 and b'Ambiguous OD/OS only' in page.data
    assert b'Review ZIP OD/OS' in page.data
    assert b'/uploads/legacy-zips/wadhwani_inference?laterality=ambiguous' in page.data
