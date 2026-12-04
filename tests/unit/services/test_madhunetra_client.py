from __future__ import annotations

import requests
import pytest

from models import AIModelIntegration
from services.madhunetra_client import MadhuNetrAIClient, MadhuNetrAIError


class Response:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.content = b"{}" if payload is not None else b""
        self.ok = 200 <= status < 300

    def json(self):
        return self._payload


class Session:
    def __init__(self, posts=None, puts=None):
        self.posts = list(posts or [])
        self.puts = list(puts or [])
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        value = self.posts.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        value = self.puts.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def test_presign_uses_token_scheme_and_submit_timeout():
    session = Session(
        posts=[
            Response(payload={"request_id": "abc", "uploads": []}),
            Response(payload={"request_id": "abc", "status": "completed"}),
        ]
    )
    client = MadhuNetrAIClient(base_url="https://wai.example/", token="secret", session=session)

    client.presign(request_id="abc", images=[])
    client.submit(request_id="abc", patient={"patient_id": "p", "age": 2}, images=[])

    assert session.calls[0][2]["headers"]["Authorization"] == "Token secret"
    assert all(call[2]["headers"]["User-Agent"] == "FundusImageXtract/1.0" for call in session.calls)
    assert session.calls[1][2]["timeout"] == 180


def test_upload_has_only_content_type_and_retries_after_three_and_five_seconds():
    sleeps = []
    session = Session(puts=[Response(503), requests.ConnectionError("signed URL secret"), Response(200)])
    client = MadhuNetrAIClient(
        base_url="https://wai.example", token="secret", session=session, sleep=sleeps.append
    )

    attempts = client.upload(upload_url="https://storage.example/signed", content_type="image/jpeg", image_bytes=b"jpeg")

    assert attempts == 3
    assert sleeps == [3, 5]
    assert all(call[2]["headers"] == {"Content-Type": "image/jpeg"} for call in session.calls)
    assert all("Authorization" not in call[2]["headers"] for call in session.calls)


def test_authentication_error_uses_stable_code():
    session = Session(posts=[Response(401, {"detail": "Invalid token."})])
    client = MadhuNetrAIClient(base_url="https://wai.example", token="secret", session=session)

    try:
        client.presign(request_id="abc", images=[])
    except MadhuNetrAIError as exc:
        assert exc.code == "authentication_failed"
        assert "secret" not in str(exc)
    else:
        raise AssertionError("expected authentication error")


def test_upload_forwards_all_presign_headers_on_every_attempt():
    headers = {"x-ms-blob-type": "BlockBlob", "x-ms-blob-content-type": "image/jpeg", "x-provider-future": "value", "content-type": "image/png"}
    session = Session(puts=[Response(503), Response(201)])
    client = MadhuNetrAIClient(base_url="https://wai.example", token="api-secret", session=session, sleep=lambda _: None)
    assert client.upload(upload_url="https://storage.example/signed", content_type="image/jpeg", image_bytes=b"image", headers=headers) == 2
    for _, _, kwargs in session.calls:
        assert kwargs["headers"] == headers
        assert "Authorization" not in kwargs["headers"]
    assert headers["content-type"] == "image/png"


def test_upload_rejects_missing_required_header_response():
    session = Session(puts=[Response(400)])
    client = MadhuNetrAIClient(base_url="https://wai.example", token="secret", session=session)
    with pytest.raises(MadhuNetrAIError) as error:
        client.upload(upload_url="https://storage.example/signed", content_type="image/jpeg", image_bytes=b"image")
    assert error.value.status_code == 400
    assert error.value.code == "upload_failed"
    assert len(session.calls) == 1


def test_submit_timeout_does_not_include_request_or_secret_in_error():
    session = Session(posts=[requests.Timeout("https://wai.example/?token=secret")] * 4)
    client = MadhuNetrAIClient(base_url="https://wai.example", token="secret", session=session, sleep=lambda _: None)

    try:
        client.submit(request_id="patient-sensitive", patient={}, images=[])
    except MadhuNetrAIError as exc:
        assert exc.code == "network_error"
        assert "secret" not in str(exc)
        assert "patient-sensitive" not in str(exc)
    else:
        raise AssertionError("expected timeout")


def test_submit_reuses_payload_with_documented_backoff():
    sleeps = []
    session = Session(
        posts=[
            Response(502, {"error": "model_unavailable", "detail": "busy"}),
            Response(502, {"error": "model_unavailable", "detail": "busy"}),
            Response(payload={"request_id": "stable", "status": "completed"}),
        ]
    )
    client = MadhuNetrAIClient(base_url="https://wai.example", token="secret", session=session, sleep=sleeps.append)

    result = client.submit(request_id="stable", patient={"patient_id": "p", "age": 2}, images=[])

    assert result["status"] == "completed"
    assert sleeps == [2, 10]
    assert [call[2]["json"]["request_id"] for call in session.calls] == ["stable"] * 3


def test_integration_encrypts_access_token_at_rest(app):
    integration = AIModelIntegration(
        ai_model_id=1,
        provider="wai_dr_dme",
        client_id="vision-centre",
        bearer_token="",
    )
    with app.app_context():
        integration.set_access_token("plain-secret")
        assert integration.access_token_encrypted != "plain-secret"
        assert integration.get_access_token() == "plain-secret"


def test_presign_retries_a_dropped_connection():
    """Two production encounters failed on a single dropped presign connection.

    Uploads and submit already retried; presign was the only unprotected step.
    """
    slept = []
    session = Session(posts=[
        requests.ConnectionError("connection reset"),
        Response(payload={"request_id": "abc", "uploads": []}),
    ])
    client = MadhuNetrAIClient(
        base_url="https://wai.example", token="secret", session=session, sleep=slept.append
    )

    result = client.presign(request_id="abc", images=[])

    assert result["request_id"] == "abc"
    assert len(session.calls) == 2
    assert slept == [3]


def test_presign_gives_up_after_one_retry():
    session = Session(posts=[
        requests.ConnectionError("reset"),
        requests.ConnectionError("reset again"),
    ])
    client = MadhuNetrAIClient(
        base_url="https://wai.example", token="secret", session=session, sleep=lambda _: None
    )

    try:
        client.presign(request_id="abc", images=[])
    except MadhuNetrAIError as exc:
        assert exc.code == "network_error"
        assert exc.retryable is True
    else:
        raise AssertionError("expected MadhuNetrAIError")
    assert len(session.calls) == 2


def test_presign_retries_a_transient_status():
    session = Session(posts=[
        Response(status=503),
        Response(payload={"request_id": "abc", "uploads": []}),
    ])
    client = MadhuNetrAIClient(
        base_url="https://wai.example", token="secret", session=session, sleep=lambda _: None
    )

    assert client.presign(request_id="abc", images=[])["request_id"] == "abc"
    assert len(session.calls) == 2


def test_presign_does_not_retry_a_client_error():
    """A 400 or 404 is a real answer - retrying only delays the failure."""
    session = Session(posts=[Response(status=400, payload={"error": "invalid_request"})])
    client = MadhuNetrAIClient(
        base_url="https://wai.example", token="secret", session=session, sleep=lambda _: None
    )

    try:
        client.presign(request_id="abc", images=[])
    except MadhuNetrAIError as exc:
        assert exc.code == "invalid_request"
        assert exc.status_code == 400
    else:
        raise AssertionError("expected MadhuNetrAIError")
    assert len(session.calls) == 1, "a 4xx must fail on the first attempt"


def test_presign_does_not_retry_a_doubled_url_404():
    """The base-URL bug that 404'd every call must still fail immediately."""
    session = Session(posts=[Response(status=404, payload={})])
    client = MadhuNetrAIClient(
        base_url="https://wai.example", token="secret", session=session, sleep=lambda _: None
    )

    try:
        client.presign(request_id="abc", images=[])
    except MadhuNetrAIError as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("expected MadhuNetrAIError")
    assert len(session.calls) == 1


def test_submit_retries_share_four_minute_budget():
    elapsed = [0.0]
    session = Session(posts=[requests.Timeout(), requests.Timeout()])
    original_post = session.post
    def post(url, **kwargs):
        elapsed[0] += kwargs["timeout"]
        return original_post(url, **kwargs)
    session.post = post
    client = MadhuNetrAIClient(base_url="https://wai.example", token="secret", session=session,
        clock=lambda: elapsed[0], sleep=lambda delay: elapsed.__setitem__(0, elapsed[0] + delay))
    with pytest.raises(MadhuNetrAIError) as error:
        client.submit(request_id="stable", patient={}, images=[])
    assert error.value.code == "submit_timeout"
    assert elapsed[0] == 240
    assert [call[2]["timeout"] for call in session.calls] == [180, 58]
    assert all(call[2]["json"]["request_id"] == "stable" for call in session.calls)
