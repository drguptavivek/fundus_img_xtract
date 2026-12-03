"""The WAI results API must distinguish unassigned rows from all projects."""
from datetime import date
from uuid import uuid4

from sqlalchemy import select, text

from data_authorization.models import ProjectRoleGrant
from models import EncounterSetImage, PatientEncounters, Project, Role
from project_configuration.models import ProjectLabUnit
from remote_inference.models import EncounterAIInferenceRun, EncounterAIImageResult
from services.wai_api_statistics import build_filters, get_filter_options, get_image_results
from tests.helpers.factories import UserFactory
from tests.integration.test_legacy_zip_wai import legacy  # noqa: F401


def test_no_project_and_mixed_filters_reach_results_api_without_scope_leak(legacy,auth_client_factory):
    db=legacy.db
    project=Project(title='Project result',code=uuid4().hex[:8],active=True)
    db.add(project);db.flush()
    db.add(ProjectLabUnit(project_id=project.id,lab_unit_id=legacy.encounter.lab_unit_id,active=True))
    encounter=PatientEncounters(name='Project encounter',patient_id='PROJECT-001',capture_date='2026-11-30',capture_date_dt=date(2026,11,30),lab_unit_id=legacy.encounter.lab_unit_id,project_id=project.id,is_set_based=True)
    db.add(encounter);db.flush()
    image=EncounterSetImage(patient_encounter_id=encounter.id,spatial_position=1,original_filename='test.jpg',folder_rel='test',project_id=project.id,hospital_id=legacy.image.hospital_id)
    db.add(image);db.flush()
    for e,field,image_id in [(legacy.encounter,'encounter_file_id',legacy.image.id),(encounter,'encounter_set_image_id',image.id)]:
        run=EncounterAIInferenceRun(patient_encounter_id=e.id,ai_model_id=legacy.dr.ai_model_id,request_id=e.uuid,status='success',source='manual')
        db.add(run);db.flush()
        db.add(EncounterAIImageResult(run_id=run.id,submitted_eye='right',**{field:image_id}))
    db.flush()
    # Statistics read the materialized encounter branch, not uncommitted ORM rows.
    # Refresh on this connection so the snapshot includes this test's seeded data.
    db.execute(text("REFRESH MATERIALIZED VIEW encounter_ai_inference_runs_mv"))
    assert {'id':'legacy_zip','label':'Legacy ZIP'} in get_filter_options(db,legacy.user)['projects']
    only=get_image_results(db,legacy.user,build_filters(project_ids=['legacy_zip']),page=1,page_size=25)
    assert only['rows'] and {r['normalized_patient_encounter_id'] for r in only['rows']}=={legacy.encounter.id}
    mixed=get_image_results(db,legacy.user,build_filters(project_ids=['legacy_zip',str(project.id)]),page=1,page_size=25)
    assert {r['normalized_patient_encounter_id'] for r in mixed['rows']}=={legacy.encounter.id,encounter.id}
    pi=UserFactory.create_ophthalmologist(db,username='pi_results_'+uuid4().hex[:8])
    role=db.scalar(select(Role).where(Role.name=='project_pi'))
    db.add(ProjectRoleGrant(user_id=pi.id,project_id=project.id,role_id=role.id,scope_type='project',active=True));db.flush()
    assert not any(r['id'] in ('legacy_zip','direct_image') for r in get_filter_options(db,pi)['projects'])
    assert not get_image_results(db,pi,build_filters(project_ids=['legacy_zip']),page=1,page_size=25)['rows']
    client=auth_client_factory(legacy.user)
    response=client.get('/api/analytics/wai-api-statistics/images?project_id=legacy_zip')
    assert response.status_code==200
    assert {r['normalized_patient_encounter_id'] for r in response.json['rows']}=={legacy.encounter.id}
