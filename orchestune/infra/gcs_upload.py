"""Create gzip objects using service-account OAuth and the GCS JSON API."""

from __future__ import annotations

import base64
import http.client
import json
import re
import time
from pathlib import Path
from urllib.parse import quote, urlencode

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_TOKEN_HOST = "oauth2.googleapis.com"
_TOKEN_PATH = "/token"
_TOKEN_URL = f"https://{_TOKEN_HOST}{_TOKEN_PATH}"
_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
_TIMEOUT_SECONDS = 30


class GcsCredentialsError(ValueError):
    """The local service-account key is unreadable or invalid."""


class GcsRequestError(OSError):
    """A Google API request failed without exposing its request or response body."""


def _base64url(value: bytes) -> bytes:
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def _jwt_part(value: dict[str, str | int]) -> bytes:
    return _base64url(json.dumps(value, separators=(",", ":")).encode())


def _service_account_assertion(key_path: Path) -> str:
    try:
        account = json.loads(key_path.read_bytes())
        if not isinstance(account, dict) or account.get("type") != "service_account":
            raise ValueError
        email, pem = account.get("client_email"), account.get("private_key")
        if not isinstance(email, str) or not email or not isinstance(pem, str):
            raise ValueError
        key = serialization.load_pem_private_key(pem.encode(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        raise GcsCredentialsError(
            "cannot read a valid Google service-account key"
        ) from None

    # Both the audience and the request endpoint are fixed, regardless of token_uri
    # in the credential file.
    now = int(time.time())
    header = _jwt_part({"alg": "RS256", "typ": "JWT"})
    claims = _jwt_part(
        {
            "iss": email,
            "scope": _SCOPE,
            "aud": _TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
        }
    )
    message = b".".join((header, claims))
    signature = key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    return b".".join((message, _base64url(signature))).decode("ascii")


def _post(
    host: str,
    path: str,
    payload: bytes,
    headers: dict[str, str],
    *,
    read_body: bool = False,
) -> tuple[int, bytes]:
    connection = http.client.HTTPSConnection(host, timeout=_TIMEOUT_SECONDS)
    try:
        connection.request("POST", path, body=payload, headers=headers)
        with connection.getresponse() as response:
            body = response.read(65536) if read_body and response.status == 200 else b""
            return response.status, body
    except (OSError, http.client.HTTPException):
        raise GcsRequestError(f"HTTPS request to {host} failed") from None
    finally:
        connection.close()


def fetch_access_token(key_path: Path) -> str:
    """Exchange a signed service-account assertion for a GCS access token."""
    form = urlencode(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": _service_account_assertion(key_path),
        }
    ).encode("ascii")
    status, body = _post(
        _TOKEN_HOST,
        _TOKEN_PATH,
        form,
        {"Content-Type": "application/x-www-form-urlencoded"},
        read_body=True,
    )
    if status != 200:
        raise GcsRequestError(f"Google OAuth token request failed (HTTP {status})")
    try:
        response = json.loads(body)
        token = response.get("access_token") if isinstance(response, dict) else None
    except ValueError:
        token = None
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
        raise GcsRequestError("Google OAuth token response was invalid")
    return token


def upload_gzip_object(
    bucket: str, name: str, payload: bytes, access_token: str
) -> None:
    """POST a create-only object. A persisted UUID makes HTTP 412 safe to replay."""
    query = urlencode({"uploadType": "media", "name": name, "ifGenerationMatch": 0})
    status, _ = _post(
        "storage.googleapis.com",
        f"/upload/storage/v1/b/{quote(bucket, safe='')}/o?{query}",
        payload,
        {"Authorization": f"Bearer {access_token}", "Content-Type": "application/gzip"},
    )
    if not 200 <= status < 300 and status != 412:
        raise GcsRequestError(f"GCS object upload failed (HTTP {status})")
