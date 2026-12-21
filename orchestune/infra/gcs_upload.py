"""Create gzip objects using service-account OAuth and the GCS JSON API."""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import re
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import (  # type: ignore[attr-defined]
    getproxies_environment,
    proxy_bypass_environment,
)

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_TOKEN_HOST = "oauth2.googleapis.com"
_TOKEN_PATH = "/token"
_TOKEN_URL = f"https://{_TOKEN_HOST}{_TOKEN_PATH}"
_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
_TIMEOUT_SECONDS = 30
_INVALID_PROXY_MESSAGE = "Invalid or unsupported HTTPS proxy configuration"
_HOSTNAME_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")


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


def _is_valid_host(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        stripped = hostname.rstrip(".")
        if not stripped or len(stripped) > 253:
            return False
        return all(_HOSTNAME_LABEL.fullmatch(label) for label in stripped.split("."))


def _validate_port_syntax(hostport: str) -> None:
    if hostport.startswith("["):
        end = hostport.find("]")
        if end < 0:
            raise ValueError
        rest = hostport[end + 1 :]
        if rest and (
            not rest.startswith(":") or not rest[1:].isascii() or not rest[1:].isdigit()
        ):
            raise ValueError
        return
    if ":" in hostport:
        _, port_text = hostport.rsplit(":", 1)
        if not port_text or not port_text.isascii() or not port_text.isdigit():
            raise ValueError


def _parse_https_proxy(value: str) -> tuple[str, int, dict[str, str] | None]:
    if not value or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value
    ):
        raise GcsRequestError(_INVALID_PROXY_MESSAGE) from None
    if "?" in value or "#" in value:
        raise GcsRequestError(_INVALID_PROXY_MESSAGE) from None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "http" or parsed.path not in ("", "/"):
            raise ValueError
        if parsed.query or parsed.fragment or not parsed.netloc:
            raise ValueError
        _validate_port_syntax(parsed.netloc.rsplit("@", 1)[-1])
        hostname = parsed.hostname
        port = 80 if parsed.port is None else parsed.port
        if not hostname or not _is_valid_host(hostname) or not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise GcsRequestError(_INVALID_PROXY_MESSAGE) from None

    headers: dict[str, str] | None = None
    if parsed.username is not None or parsed.password is not None:
        user = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        headers = {"Proxy-Authorization": f"Basic {token}"}
    return hostname, port, headers


def _https_connection(host: str) -> http.client.HTTPSConnection:
    proxies = getproxies_environment()
    proxy_url = proxies.get("https")
    if not proxy_url:
        return http.client.HTTPSConnection(host, timeout=_TIMEOUT_SECONDS)

    # Validate before NO_PROXY checks so malformed settings cannot be masked.
    proxy_host, proxy_port, proxy_headers = _parse_https_proxy(proxy_url)
    if proxy_bypass_environment(f"{host}:443", proxies):
        return http.client.HTTPSConnection(host, timeout=_TIMEOUT_SECONDS)

    connection: http.client.HTTPSConnection | None = None
    try:
        connection = http.client.HTTPSConnection(
            proxy_host, proxy_port, timeout=_TIMEOUT_SECONDS
        )
        if proxy_headers is not None:
            connection.set_tunnel(host, 443, headers=proxy_headers)
        else:
            connection.set_tunnel(host, 443)
        return connection
    except (OSError, http.client.HTTPException, ValueError):
        if connection is not None:
            connection.close()
        raise GcsRequestError(f"HTTPS request to {host} failed") from None


def _post(
    host: str,
    path: str,
    payload: bytes,
    headers: dict[str, str],
    *,
    read_body: bool = False,
) -> tuple[int, bytes]:
    connection = _https_connection(host)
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
