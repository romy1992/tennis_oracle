"""Bucket Railway S3-compatible dei modelli (stesso schema di Soccer-Oracle).

Variabili `ARCHIVE_BUCKET_*` (reference variables Railway, lette solo a runtime). Senza variabili il bucket
e' spento (`is_configured() == False`): il serving usa i file nell'immagine, come prima.
"""

from __future__ import annotations

import os
import threading
from typing import Any

_ENV = {
    "endpoint": "ARCHIVE_BUCKET_ENDPOINT",
    "access_key_id": "ARCHIVE_BUCKET_ACCESS_KEY_ID",
    "secret_access_key": "ARCHIVE_BUCKET_SECRET_ACCESS_KEY",
    "bucket_name": "ARCHIVE_BUCKET_NAME",
}

_lock = threading.Lock()
_client: Any = None
_bucket_name: str | None = None
_test_override = False


class BucketKeyNotFound(KeyError):
    """La chiave richiesta non esiste nel bucket."""


def is_configured() -> bool:
    if _test_override:
        return _client is not None
    return all(os.environ.get(name) for name in _ENV.values())


def _get_client() -> tuple[Any, str]:
    global _client, _bucket_name
    if _client is not None:
        return _client, _bucket_name or ""
    with _lock:
        if _client is None:
            missing = [name for name in _ENV.values() if not os.environ.get(name)]
            if missing:
                raise RuntimeError(f"Bucket modelli non configurato: mancano {missing}")
            import boto3
            from botocore.config import Config

            _client = boto3.client(
                "s3",
                endpoint_url=os.environ[_ENV["endpoint"]],
                aws_access_key_id=os.environ[_ENV["access_key_id"]],
                aws_secret_access_key=os.environ[_ENV["secret_access_key"]],
                region_name=os.environ.get("ARCHIVE_BUCKET_REGION") or "auto",
                config=Config(max_pool_connections=10),
            )
            _bucket_name = os.environ[_ENV["bucket_name"]]
    return _client, _bucket_name or ""


def _is_not_found(exc: Exception) -> bool:
    response = getattr(exc, "response", None) or {}
    code = response.get("Error", {}).get("Code", "")
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in ("404", "NoSuchKey", "NotFound") or status == 404


def get_bytes(key: str) -> bytes:
    client, bucket = _get_client()
    try:
        return client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception as exc:
        if _is_not_found(exc):
            raise BucketKeyNotFound(key) from exc
        raise


def put_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
    client, bucket = _get_client()
    client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)


def exists(key: str) -> bool:
    try:
        get_bytes(key)
        return True
    except BucketKeyNotFound:
        return False


def set_client_for_tests(client: Any, bucket_name: str = "test-bucket") -> None:
    """SOLO test: un client finto (vedi tests) al posto di boto3."""
    global _client, _bucket_name, _test_override
    _client, _bucket_name, _test_override = client, bucket_name, True


def reset_client_for_tests() -> None:
    global _client, _bucket_name, _test_override
    _client, _bucket_name, _test_override = None, None, False
