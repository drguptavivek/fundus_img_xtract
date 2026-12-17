"""Unit tests for multi-provider validation, SSRF protection, and boto3 client/probe."""
from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from object_storage.client import (
    _build_botocore_config,
    _effective_addressing_style,
    delete_object,
    generate_presigned_url,
    head_object,
    invalidate_client_cache,
    probe_connection,
    put_bytes,
)
from object_storage.exceptions import StorageValidationError
from object_storage.validation import (
    apply_key_prefix,
    extract_safe_https_origin,
    validate_bucket_name,
    validate_endpoint_url,
    validate_key_prefix,
    validate_object_key,
    validate_region,
)


def test_bucket_validation_supports_gcs_aws_r2_and_blocks_unsafe_names():
    assert validate_bucket_name("my-fundus-bucket-01", provider="aws") == "my-fundus-bucket-01"
    assert validate_bucket_name("my_gcs_bucket", provider="gcp") == "my_gcs_bucket"
    assert validate_bucket_name("assets.hospital.example", provider="gcp") == "assets.hospital.example"
    assert validate_bucket_name("r2-bucket-name", provider="r2") == "r2-bucket-name"

    with pytest.raises(StorageValidationError):
        validate_bucket_name("bad_aws_bucket", provider="aws")
    with pytest.raises(StorageValidationError):
        validate_bucket_name("192.168.1.1", provider="gcp")
    with pytest.raises(StorageValidationError):
        validate_bucket_name("bad..bucket", provider="gcp")
    with pytest.raises(StorageValidationError):
        validate_bucket_name("ab", provider="gcp")


def test_endpoint_validation_provider_defaults_and_ssrf_blocks(monkeypatch):
    monkeypatch.delenv("S3_ALLOW_LOCAL_HTTP_ENDPOINTS", raising=False)

    assert validate_endpoint_url(None, provider="gcp") == "https://storage.googleapis.com"
    assert validate_endpoint_url("", provider="aws") is None
    assert (
        validate_endpoint_url(None, provider="r2", provider_account_id="acct12345")
        == "https://acct12345.r2.cloudflarestorage.com"
    )
    assert validate_endpoint_url("https://fsn1.your-objectstorage.com/", provider="hetzner") == (
        "https://fsn1.your-objectstorage.com"
    )

    # SSRF / plain HTTP / delimiter injection must be blocked
    for bad in (
        "http://evil.example/localhost",
        "http://169.254.169.254",
        "https://169.254.169.254",
        "https://127.0.0.1:9000",
        "https://10.0.0.5:9000",
        "https://localhost:9000",
        "https://user:pass@storage.googleapis.com",
        "https://storage.googleapis.com;script-src *",
    ):
        with pytest.raises(StorageValidationError):
            validate_endpoint_url(bad, provider="other")

    # Local dev MinIO allowed ONLY when explicitly enabled
    monkeypatch.setenv("S3_ALLOW_LOCAL_HTTP_ENDPOINTS", "true")
    assert validate_endpoint_url("http://127.0.0.1:9000", provider="minio") == "http://127.0.0.1:9000"


def test_region_prefix_key_and_csp_origin_validation():
    assert validate_region("", provider="gcp") == "auto"
    assert validate_region("asia-south1", provider="gcp") == "asia-south1"
    assert validate_key_prefix("/eyeimgmgr/prod/") == "eyeimgmgr/prod"
    assert apply_key_prefix("files/a.jpg", key_prefix="eyeimgmgr") == "eyeimgmgr/files/a.jpg"
    assert apply_key_prefix("eyeimgmgr/files/a.jpg", key_prefix="eyeimgmgr") == "eyeimgmgr/files/a.jpg"

    with pytest.raises(StorageValidationError):
        validate_object_key("../etc/passwd")

    assert extract_safe_https_origin("https://storage.googleapis.com/bucket/key?X-Amz-Sig=1") == (
        "https://storage.googleapis.com"
    )
    assert extract_safe_https_origin("http://127.0.0.1:9000/bucket/key") is None


def test_botocore_config_sets_gcs_compatible_checksum_flags_and_dotted_bucket_path_style():
    cfg = _build_botocore_config("path")
    assert cfg.signature_version == "s3v4"
    assert cfg.request_checksum_calculation == "when_required"
    assert cfg.response_checksum_validation == "when_required"
    assert cfg.s3 == {"addressing_style": "path"}

    assert _effective_addressing_style("auto", "assets.hospital.org", "https://storage.googleapis.com") == "path"
    assert _effective_addressing_style("auto", "plain-bucket", "https://storage.googleapis.com") == "auto"


def test_head_and_delete_handle_404_client_error_cleanly():
    fake_client = MagicMock()
    err_404 = ClientError({"Error": {"Code": "404", "Message": "Not Found"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
    fake_client.head_object.side_effect = err_404
    fake_client.delete_object.side_effect = err_404

    cfg = SimpleNamespace(id=1, bucket_name="my-bucket", key_prefix="eyeimgmgr", credentials_version=1)
    assert head_object(cfg, object_key="files/missing.jpg", s3_client=fake_client) is None
    assert delete_object(cfg, object_key="files/missing.jpg", s3_client=fake_client) is True


def test_put_bytes_attaches_sha256_and_presign_time_bucket_caches(monkeypatch):
    invalidate_client_cache()
    fake_client = MagicMock()
    fake_client.put_object.return_value = {"ETag": '"abc123"'}
    call_count = 0

    def _presign(_op, Params, ExpiresIn):
        nonlocal call_count
        call_count += 1
        return f"https://storage.googleapis.com/{Params['Bucket']}/{Params['Key']}?sig={call_count}&exp={ExpiresIn}"

    fake_client.generate_presigned_url.side_effect = _presign
    monkeypatch.setattr("object_storage.client.get_s3_client", lambda _cfg: fake_client)

    cfg = SimpleNamespace(id=99, bucket_name="bkt", key_prefix="eyeimgmgr", credentials_version=1, scope="global")
    res = put_bytes(cfg, object_key="files/test.jpg", data=b"hello", content_type="image/jpeg")
    assert res.full_key == "eyeimgmgr/files/test.jpg"
    assert res.etag == "abc123"
    assert len(res.sha256) == 64
    put_kwargs = fake_client.put_object.call_args.kwargs
    assert "ServerSideEncryption" not in put_kwargs
    assert put_kwargs["Metadata"]["sha256"] == res.sha256

    u1 = generate_presigned_url(cfg, object_key="files/test.jpg", expires_in=300)
    u2 = generate_presigned_url(cfg, object_key="files/test.jpg", expires_in=300)
    assert u1 == u2
    assert call_count == 1

    invalidate_client_cache(99)
    u3 = generate_presigned_url(cfg, object_key="files/test.jpg", expires_in=300)
    assert u3 != u1
    assert call_count == 2


def test_probe_connection_runs_all_five_steps_and_cleans_up(monkeypatch):
    stored: dict[str, bytes] = {}
    fake_client = MagicMock()

    def _put(Bucket, Key, Body, ContentType):
        stored[Key] = Body
        return {"ETag": '"ok"'}

    def _head(Bucket, Key):
        return {"ContentLength": len(stored[Key])}

    def _get(Bucket, Key):
        return {"Body": BytesIO(stored[Key])}

    def _delete(Bucket, Key):
        stored.pop(Key, None)
        return {}

    fake_client.put_object.side_effect = _put
    fake_client.head_object.side_effect = _head
    fake_client.get_object.side_effect = _get
    fake_client.delete_object.side_effect = _delete
    fake_client.generate_presigned_url.side_effect = lambda _op, Params, ExpiresIn: f"https://storage.googleapis.com/{Params['Bucket']}/{Params['Key']}"

    class _FakeHttpResp:
        def __init__(self, body: bytes):
            self.status = 200
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("object_storage.client.create_s3_client_from_creds", lambda **_kw: fake_client)
    monkeypatch.setattr(
        "object_storage.client.urllib.request.urlopen",
        lambda req, timeout=15: _FakeHttpResp(next(iter(stored.values()))),
    )

    result = probe_connection(
        provider="gcp",
        bucket_name="my_gcs_bucket",
        region="asia-south1",
        access_key="GOOG1E_KEY",
        secret_key="SECRET",
        resolve_dns=False,
    )
    assert result.ok is True
    assert [s.step for s in result.steps] == ["put_object", "head_object", "get_object", "presigned_get", "delete_object"]
    assert stored == {}  # probe object cleaned up
