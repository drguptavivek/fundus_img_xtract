from types import SimpleNamespace

import pytest

from report_ocr.demographics import Demographics, parse_ocr_data, fill_missing


def data(text,confidence=96):
    words=text.split()
    return {'text':words,'conf':[confidence]*len(words)}


@pytest.mark.parametrize('text,age,sex',[
    ('Gender: Female Age: 70',70,'female'),
    ('Age: 65 Gender: Male',65,'male'),
    ('Sex F Age 0',0,'female'),
    ('Age: 120 Gender: Other',120,'other'),
    ('Age: 121 Gender: Male',None,'male'),
    ('Age: 7O Gender: Female',None,'female'),
    ('Age: 12 months Gender: Female',None,'female'),
    ('Age: 6.5 Gender: Male',None,'male'),
    ('Age: 70 Age: 71 Gender: Female',None,'female'),
    ('Age: 70 Gender: Female Sex: Male',70,None),
    ('Patient: someone 70 Female',None,None),
])
def test_explicit_unambiguous_fields_only(text,age,sex):
    assert parse_ocr_data(data(text))==Demographics(age,sex)


def test_low_confidence_and_missing_confidence_are_omitted():
    assert parse_ocr_data(data('Gender: Female Age: 70',60))==Demographics()
    assert parse_ocr_data({'text':['Age:','70']})==Demographics()
    assert parse_ocr_data(data('Age: 70 Gender: Female')).to_dict()=={'patient_age_yrs':70,'sex':'female'}


def test_fill_preserves_existing_nested_metadata_and_adds_no_source_or_flags():
    e=SimpleNamespace(metadata_json={'patient':{'patient_age_yrs':42},'unrelated':'keep'})
    assert fill_missing(e,Demographics(70,'female'))==('sex',)
    assert e.metadata_json=={'patient':{'patient_age_yrs':42},'unrelated':'keep','sex':'female'}
    assert fill_missing(e,Demographics(70,'male'))==()
    empty=SimpleNamespace(metadata_json=None)
    assert fill_missing(empty,Demographics())==() and empty.metadata_json is None
    assert fill_missing(empty,Demographics(70,'female'))==('patient_age_yrs','sex')
    assert empty.metadata_json=={'patient_age_yrs':70,'sex':'female'}


def test_backfill_is_manual_sequential_without_gap_and_logs_each_pdf(tmp_path,monkeypatch,capsys):
    from scripts import backfill_legacy_zip_demographics as script
    from report_ocr.backfill import Inventory,WorkItem
    monkeypatch.setattr(script,'worklist',lambda limit:Inventory(tuple(WorkItem(n,()) for n in (1,2,3)),2))
    values=iter((Demographics(70,'female'),Demographics(),Demographics(65,None)))
    monkeypatch.setattr(script,'extract_item',lambda item:next(values))
    calls=[];gaps=[]
    monkeypatch.setattr(script,'apply_item',lambda eid,result:(calls.append(eid) or tuple(result.to_dict())))
    monkeypatch.setattr(script.time,'sleep',lambda seconds:gaps.append(seconds))
    log=tmp_path/'apply.log'
    assert script.main(['--apply','--log-file',str(log)])==0
    assert gaps==[] and calls==[1,3]
    output=capsys.readouterr().out
    for n in (1,2,3):assert f'PDF {n} of 3' in output
    assert 'SUCCESS' in output and 'SKIPPED' in output and 'updated=2' in output
    assert log.stat().st_mode & 0o777==0o600
    assert 'source_pdf' not in output


def test_preview_never_writes(tmp_path,monkeypatch):
    from scripts import backfill_legacy_zip_demographics as script
    from report_ocr.backfill import Inventory,WorkItem
    monkeypatch.setattr(script,'worklist',lambda limit:Inventory((WorkItem(1,()),),0))
    monkeypatch.setattr(script,'extract_item',lambda item:Demographics(70,'female'))
    def forbidden(*args):raise AssertionError('Preview must not write')
    monkeypatch.setattr(script,'apply_item',forbidden)
    assert script.main(['--limit','1','--log-file',str(tmp_path/'preview.log')])==0


def test_sparse_ocr_word_order_is_reconstructed_from_field_positions():
    shuffled={'text':['70','Age:','Female','Gender:'],'conf':[96]*4,
              'left':[1893,1770,1170,1006],'top':[462,462,460,460],'height':[30,37,32,30]}
    assert parse_ocr_data(shuffled)==Demographics(70,'female')


def test_backfill_database_updates_only_missing_fields_and_legacy_rows(db_session,core_test_data,monkeypatch):
    from contextlib import contextmanager
    from datetime import date
    from uuid import uuid4
    from models import PatientEncounters,ZipFile,Project
    from report_ocr import backfill
    z=ZipFile(zip_filename=uuid4().hex+'.zip',md5_hash=uuid4().hex,upload_date=date(2025,12,18))
    db_session.add(z);db_session.flush()
    e=PatientEncounters(name='Demographic test',patient_id='DEM-TEST',capture_date='2025-04-01',zip_file_id=z.id,lab_unit_id=core_test_data['lab_unit'].id,is_set_based=False,metadata_json={'unrelated':'keep'})
    db_session.add(e);db_session.flush()
    @contextmanager
    def transaction():
        yield db_session
        db_session.flush()
    monkeypatch.setattr(backfill,'transaction_scope',transaction)
    assert backfill.apply_item(e.id,Demographics(70,'female'))==('patient_age_yrs','sex')
    assert e.metadata_json=={'unrelated':'keep','patient_age_yrs':70,'sex':'female'}
    assert backfill.apply_item(e.id,Demographics(65,'male'))==()
    assert e.encounter_verified_status is None
    project=Project(title='Other project',code=uuid4().hex[:8],active=True)
    db_session.add(project);db_session.flush()
    e.project_id=project.id;db_session.flush()
    assert backfill.apply_item(e.id,Demographics(65,'male'))==()


def test_missing_age_is_recovered_from_second_page_and_stops_when_clear(monkeypatch):
    import fitz
    from report_ocr import demographics
    class Page:
        def get_pixmap(self,**kwargs):
            return SimpleNamespace(width=2,height=2,samples=b'\xff'*12)
    class Doc:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def __len__(self):return 3
        def __iter__(self):return iter((Page(),Page(),Page()))
    monkeypatch.setattr(fitz,'open',lambda *a,**kw:Doc())
    calls=[]
    values=iter((Demographics(None,'female'),Demographics(70,'female')))
    def extract(image):
        calls.append(image)
        return next(values)
    monkeypatch.setattr(demographics,'extract_from_image',extract)
    assert demographics.extract_pdf('report.pdf',required_fields=('patient_age_yrs',))==Demographics(70,'female')
    assert len(calls)==2


def test_cross_page_disagreement_is_omitted_without_review_flags():
    from report_ocr.demographics import combine_readings
    assert combine_readings([Demographics(70,None),Demographics(None,'female')])==Demographics(70,'female')
    assert combine_readings([Demographics(70,'female'),Demographics(71,'female')])==Demographics(None,'female')


def test_backfill_requests_the_missing_field_not_already_stored_sex(monkeypatch):
    from report_ocr import backfill
    captured=[]
    monkeypatch.setattr(backfill,'read_source',lambda source:'report.pdf')
    monkeypatch.setattr(backfill,'extract_pdf',lambda source,**kwargs:(captured.append(kwargs['required_fields']) or Demographics(70,'female')))
    item=backfill.WorkItem(545,(backfill.Source('report.pdf'),),('patient_age_yrs',))
    assert backfill.extract_item(item)==Demographics(70,'female')
    assert captured==[('patient_age_yrs',)]


@pytest.mark.parametrize('age,enlarge',[(55,False),(57,True),(76,False)])
def test_tight_age_line_fallback_keeps_confidence_and_requires_agreement(monkeypatch,age,enlarge):
    import sys
    from PIL import Image
    from report_ocr import demographics
    image=Image.new('RGB',(2480,3509),'white')
    width=int(2480*.88)-int(2480*.69)
    height=int(3509*.145)-int(3509*.125)
    def ocr(crop,**kwargs):
        expected=(width*3,height*3) if enlarge else (width,height)
        if crop.size==expected:
            return {'text':['Age:',str(age)],'conf':[96,93]}
        return {'text':[],'conf':[]}
    monkeypatch.setitem(sys.modules,'pytesseract',SimpleNamespace(image_to_data=ocr,Output=SimpleNamespace(DICT='dict')))
    assert demographics.extract_from_image(image).age==age
    assert demographics.MIN_CONFIDENCE==85


def test_tight_age_line_still_omits_low_confidence_or_disagreeing_reads(monkeypatch):
    import sys
    from PIL import Image
    from report_ocr import demographics
    image=Image.new('RGB',(2480,3509),'white')
    def ocr(crop,**kwargs):
        return {'text':['Age:','55'],'conf':[96,60]}
    monkeypatch.setitem(sys.modules,'pytesseract',SimpleNamespace(image_to_data=ocr,Output=SimpleNamespace(DICT='dict')))
    assert demographics.extract_from_image(image).age is None
