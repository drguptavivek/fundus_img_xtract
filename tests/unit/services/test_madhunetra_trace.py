import json
import logging

import pytest
import requests

from services.madhunetra_trace import HTTPTrace


@pytest.fixture(autouse=True)
def capture_wai(monkeypatch):
    monkeypatch.setattr(logging.getLogger("wai"), "propagate", True)


def events(caplog):
    return [json.loads(r.message.split(' ', 1)[1]) for r in caplog.records if r.message.startswith('madhunetrai_http ')]


def test_trace_redacts_secrets_but_preserves_provider_error_and_correlation(caplog):
    caplog.set_level(logging.INFO, logger='wai')
    class Session:
        def post(self, url, **kwargs):
            response = requests.Response()
            response.status_code = 502
            response.headers['Set-Cookie'] = 'session=secret-cookie'
            response._content = b'{"error":"grading_failed","detail":"The model could not grade any of the submitted images.","upload_url":"https://blob.example/object?sig=secret-signature"}'
            return response
    trace = HTTPTrace('secret-token')
    trace.request(Session(), 'POST', 'https://api.example/api/inference/', stage='submit', headers={'Authorization':'Token secret-token'}, json={'request_id':'encounter-uuid','patient':{'patient_id':'private-patient'},'images':[{'original_filename':'private-name.jpg'}]}, timeout=180)
    output = caplog.text
    for secret in ['secret-token','private-patient','private-name.jpg','secret-cookie','secret-signature']:
        assert secret not in output
    request, response = events(caplog)
    assert request['request_id'] == response['request_id'] == 'encounter-uuid'
    assert request['trace_id'] == response['trace_id']
    assert response['body']['detail'] == 'The model could not grade any of the submitted images.'
    assert response['http_status'] == 502
    assert request['url'] == 'https://api.example/api/inference/'


def test_upload_transport_failure_logs_hash_and_sanitizes_exception(caplog):
    caplog.set_level(logging.INFO, logger='wai')
    class Session:
        def put(self, url, **kwargs):
            raise requests.ConnectionError('Reset '+url+'\nforged log')
    trace = HTTPTrace('token-value')
    with pytest.raises(requests.ConnectionError):
        trace.request(Session(), 'PUT', 'https://blob.example/object?sig=credential', stage='upload', data=b'raw-image-bytes', headers={'x-ms-blob-type':'BlockBlob'})
    request, failure = events(caplog)
    assert request['body']['bytes'] == 15
    assert len(request['body']['sha256']) == 64
    assert request['headers']['x-ms-blob-type'] == 'BlockBlob'
    assert failure['exception_type'] == 'ConnectionError'
    assert 'credential' not in caplog.text
    assert 'raw-image-bytes' not in caplog.text
    assert '\nforged log' not in caplog.text


def test_non_json_response_and_retries_are_captured(caplog):
    caplog.set_level(logging.INFO, logger='wai')
    class Session:
        def post(self, url, **kwargs):
            response=requests.Response(); response.status_code=502
            response._content=b'<html>Bad gateway</html>'
            return response
    trace=HTTPTrace('secret')
    for _ in range(2):
        trace.request(Session(),'POST','https://api.example/',stage='submit')
    rows=events(caplog)
    assert rows[1]['body']=='<html>Bad gateway</html>'
    assert rows[2]['attempt']==2


def test_long_response_keeps_valid_json_and_marks_truncation(caplog):
    caplog.set_level(logging.INFO, logger='wai')
    trace = HTTPTrace('secret')
    trace.emit({'event': 'response', 'body': {'detail': 'x' * 40000}})
    assert events(caplog)[0]['body']['truncated'] is True
