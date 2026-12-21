"""The sync entrypoint with real local artifacts and mocked Google HTTPS."""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from orchestune.cli import main
from orchestune.infra.gcs_upload import GcsRequestError, fetch_access_token

pytestmark = pytest.mark.integration

_PROXY_ENV_KEYS = (
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)


@pytest.fixture
def sync_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/example/project.git"],
        check=True,
    )
    for key in (
        "ORCHESTUNE_TELEMETRY_BUCKET_URI",
        "ORCHESTUNE_TELEMETRY_KEY_PATH",
        "ORCHESTUNE_TELEMETRY_SOURCE",
        *_PROXY_ENV_KEYS,
    ):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "run_state.json").write_bytes(b'{"keep":true}')
    return tmp_path


def _invoke(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    with monkeypatch.context() as patch, pytest.raises(SystemExit) as exit_info:
        patch.setattr(sys, "argv", ["orchestune", "maintenance", "sync", *args])
        main()
    code = exit_info.value.code
    assert isinstance(code, int)
    return code


def test_unconfigured_is_noop(
    sync_repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _invoke(monkeypatch, "--apply") == 0
    assert "not configured" in capsys.readouterr().out
    assert not (sync_repo / ".orchestune").exists()


def _write_inputs(root: Path) -> bytes:
    event = {
        "timestamp": "2026-12-10T18:00:00Z",
        "parent_issue": 72,
        "timings": {
            "elapsed_seconds": 8,
            "gh": {"calls": 4, "seconds": 1.5},
            "phases": {"scheduling": {"seconds": 2}, "do-not-export": {"seconds": 4}},
        },
        "integrator_retries": [
            {"reason_code": "do-not-export", "raw_reason": "secret"}
        ],
        "body": "do-not-export",
    }
    data = (json.dumps(event) + "\n{truncated\n").encode()
    (root / "events.jsonl").write_bytes(data)
    archives = root / ".orchestune" / "archives"
    archives.mkdir(parents=True)
    (archives / "events.jsonl.gz").write_bytes(
        gzip.compress(data.splitlines()[0] + b"\n")
    )
    reports = root / ".orchestune" / "reports" / "dispatch" / "parent-72"
    for mode in ("apply", "preview"):
        folder = reports / mode
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(
            json.dumps(
                {
                    "applied": mode == "apply",
                    "completion_events": [
                        {"issue_number": 80, "action": "completed"},
                        {"issue_number": 82, "action": "merged"},
                        {"issue_number": 83, "action": "completed_no_commits"},
                    ],
                    "pre_integration_cycle": {
                        "completion_events": [
                            {"issue_number": 80, "action": "already_merged"},
                            {"issue_number": 81, "action": "completed"},
                        ],
                    },
                    "parent_integration": {
                        "observed_at": "2026-12-10T18:00:00Z",
                        "executed": True,
                        "status": "no_done_tasks",
                        "failures": [{"reason": "do-not-export"}],
                    },
                }
            ),
            encoding="utf-8",
        )
    return data


def test_preview_counts_records_without_key_or_checkpoint(
    sync_repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_inputs(sync_repo)
    (sync_repo / "orchestune.toml").write_text(
        'telemetry-bucket-uri = "gs://test-bucket"\n'
        'telemetry-key-path = "missing.json"\n',
        encoding="utf-8",
    )

    assert _invoke(monkeypatch) == 0
    output = capsys.readouterr()
    assert "records=3" in output.out
    assert (
        "gs://test-bucket/telemetry/repo=example__project/dt=2026-12-10/" in output.out
    )
    assert "malformed" in output.err
    assert not (sync_repo / ".orchestune" / "telemetry-sync").exists()


class _Response:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self._body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def read(self, limit: int) -> bytes:
        return self._body[:limit]


class _GoogleEndpoint:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.upload_statuses: list[int] = []
        self.connections: list[_Connection] = []
        self.tunnel_error: Exception | None = None

    def connect(
        self, host: str, port: int | None = None, *, timeout: int
    ) -> _Connection:
        assert timeout > 0
        connection = _Connection(self, host, port, timeout)
        self.connections.append(connection)
        return connection


class _Connection:
    def __init__(
        self,
        endpoint: _GoogleEndpoint,
        host: str,
        port: int | None,
        timeout: int,
    ) -> None:
        self.endpoint = endpoint
        self.host = host
        self.port = port
        self.timeout = timeout
        self.tunnel: tuple[str, int | None, dict[str, str] | None] | None = None
        self.closed = False

    @property
    def target_host(self) -> str:
        return self.tunnel[0] if self.tunnel is not None else self.host

    def set_tunnel(
        self,
        host: str,
        port: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.tunnel = (host, port, headers)
        if self.endpoint.tunnel_error is not None:
            raise self.endpoint.tunnel_error

    def request(
        self, method: str, path: str, *, body: bytes, headers: dict[str, str]
    ) -> None:
        assert method == "POST"
        self.endpoint.requests.append((self.target_host, path, headers, body))

    def getresponse(self) -> _Response:
        if self.target_host == "oauth2.googleapis.com":
            return _Response(200, b'{"access_token":"test-token"}')
        status = self.endpoint.upload_statuses.pop(0)
        if status == 0:
            raise http.client.RemoteDisconnected("response lost")
        return _Response(status)

    def close(self) -> None:
        self.closed = True


def _configure_key(root: Path, monkeypatch: pytest.MonkeyPatch) -> rsa.RSAPrivateKey:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    (root / "test-account.json").write_text(
        json.dumps(
            {
                "type": "service_account",
                "client_email": "test@example.invalid",
                "private_key": pem.decode(),
                "token_uri": "https://untrusted.invalid/token",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCHESTUNE_TELEMETRY_BUCKET_URI", "gs://test-bucket")
    monkeypatch.setenv("ORCHESTUNE_TELEMETRY_KEY_PATH", "test-account.json")
    monkeypatch.setenv("ORCHESTUNE_TELEMETRY_SOURCE", "vm")
    return key


def _json_part(part: bytes) -> dict[str, object]:
    decoded = json.loads(base64.urlsafe_b64decode(part + b"=" * (-len(part) % 4)))
    assert isinstance(decoded, dict)
    return decoded


def _assert_token_request(
    request: tuple[str, str, dict[str, str], bytes], key: rsa.RSAPrivateKey
) -> None:
    host, path, headers, payload = request
    assert (host, path) == ("oauth2.googleapis.com", "/token")
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"
    form = parse_qs(payload.decode())
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    head, claims, signature = form["assertion"][0].encode().split(b".")
    assert _json_part(head)["alg"] == "RS256"
    decoded = _json_part(claims)
    assert decoded["aud"] == "https://oauth2.googleapis.com/token"
    assert decoded["scope"] == "https://www.googleapis.com/auth/devstorage.read_write"
    assert decoded["iss"] == "test@example.invalid"
    key.public_key().verify(
        base64.urlsafe_b64decode(signature + b"=" * (-len(signature) % 4)),
        head + b"." + claims,
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def _assert_upload(request: tuple[str, str, dict[str, str], bytes]) -> None:
    host, path, headers, body = request
    assert host == "storage.googleapis.com"
    url = urlsplit(path)
    assert url.path == "/upload/storage/v1/b/test-bucket/o"
    params = parse_qs(url.query)
    assert params["uploadType"] == ["media"]
    assert params["ifGenerationMatch"] == ["0"]
    assert params["name"][0].startswith(
        "telemetry/repo=example__project/dt=2026-12-10/"
    )
    assert "-vm-" in params["name"][0]
    assert params["name"][0].endswith(".jsonl.gz")
    assert headers == {
        "Authorization": "Bearer test-token",
        "Content-Type": "application/gzip",
    }

    raw = gzip.decompress(body)
    for secret in (b"do-not-export", b"secret", b"test@example.invalid", b"test-token"):
        assert secret not in raw
    records = [json.loads(line) for line in raw.splitlines()]
    assert all(record["schema_version"] == 1 for record in records)
    assert all(record["parent_issue"] == 72 for record in records)
    assert [record["event_type"] for record in records] == [
        "cycle_summary",
        "integrator_retry",
        "dispatch_summary",
    ]
    assert records[0]["timings"] == {
        "elapsed_seconds": 8,
        "gh_calls": 4,
        "gh_seconds": 1.5,
        "phases": {"scheduling": 2},
    }
    assert records[1]["reason_code"] == "unknown"
    assert records[2]["completed_tasks"] == 3
    assert records[2]["integration_status"] == "no_done_tasks"
    assert records[2]["integration_failures"] == 1


@pytest.mark.parametrize("first_status", [200, 0, 403])
def test_apply_and_resume_use_the_same_create_only_object(
    sync_repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    first_status: int,
) -> None:
    events_before = _write_inputs(sync_repo)
    key = _configure_key(sync_repo, monkeypatch)
    google = _GoogleEndpoint()
    google.upload_statuses = [first_status] + {200: [], 0: [412], 403: [200]}[
        first_status
    ]
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == (0 if first_status == 200 else 1)
    _assert_token_request(google.requests[0], key)
    _assert_upload(google.requests[1])
    assert all(conn.tunnel is None for conn in google.connections)
    assert all(conn.closed for conn in google.connections)
    (checkpoint,) = (sync_repo / ".orchestune" / "telemetry-sync").glob("*.json")
    if first_status != 200:
        assert json.loads(checkpoint.read_bytes())["sent"] == []
        assert "maintenance failed" in capsys.readouterr().err
        assert _invoke(monkeypatch, "--apply") == 0
        assert google.requests[3] == google.requests[1]

    final_state = json.loads(checkpoint.read_bytes())
    assert final_state["pending"] is None
    assert len(final_state["sent"]) == 3
    request_count = len(google.requests)
    capsys.readouterr()
    assert _invoke(monkeypatch, "--apply") == 0
    assert "records=0" in capsys.readouterr().out
    assert len(google.requests) == request_count
    assert (sync_repo / "events.jsonl").read_bytes() == events_before
    assert (sync_repo / "run_state.json").read_bytes() == b'{"keep":true}'


def test_partial_config_and_bad_key(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ORCHESTUNE_TELEMETRY_BUCKET_URI", "gs://test-bucket")
    assert _invoke(monkeypatch, "--apply") == 0
    assert "warning" in capsys.readouterr().err
    assert not (sync_repo / ".orchestune").exists()

    _write_inputs(sync_repo)
    (sync_repo / "malformed-key.json").write_text("do-not-export", encoding="utf-8")
    monkeypatch.setenv("ORCHESTUNE_TELEMETRY_KEY_PATH", "malformed-key.json")
    assert _invoke(monkeypatch, "--apply") == 2
    error = capsys.readouterr().err
    assert "service-account key" in error
    assert "do-not-export" not in error
    assert not list((sync_repo / ".orchestune" / "telemetry-sync").glob("*.json"))


@pytest.mark.parametrize(
    ("env_key", "proxy_url", "expected_host", "expected_port"),
    [
        ("HTTPS_PROXY", "http://proxy.example:8080", "proxy.example", 8080),
        ("https_proxy", "http://proxy.example:8080", "proxy.example", 8080),
        ("HTTPS_PROXY", "http://proxy.example", "proxy.example", 80),
        ("HTTPS_PROXY", "http://[::1]:8443", "::1", 8443),
    ],
)
def test_https_proxy_tunnels_oauth_and_gcs(
    sync_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    proxy_url: str,
    expected_host: str,
    expected_port: int,
) -> None:
    _write_inputs(sync_repo)
    key = _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv(env_key, proxy_url)
    google = _GoogleEndpoint()
    google.upload_statuses = [200]
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == 0
    _assert_token_request(google.requests[0], key)
    _assert_upload(google.requests[1])
    assert [(c.host, c.port, c.tunnel) for c in google.connections] == [
        (expected_host, expected_port, ("oauth2.googleapis.com", 443, None)),
        (expected_host, expected_port, ("storage.googleapis.com", 443, None)),
    ]
    assert all(c.closed for c in google.connections)


def test_https_proxy_basic_auth_sets_proxy_authorization_only_on_tunnel(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_inputs(sync_repo)
    key = _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv(
        "HTTPS_PROXY", "http://dummy-user%40dom:p%3Assword@proxy.example:8080"
    )
    google = _GoogleEndpoint()
    google.upload_statuses = [200]
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == 0
    _assert_token_request(google.requests[0], key)
    _assert_upload(google.requests[1])
    expected_token = base64.b64encode(b"dummy-user@dom:p:ssword").decode("ascii")
    expected_headers = {"Proxy-Authorization": f"Basic {expected_token}"}
    assert [(c.host, c.port, c.tunnel) for c in google.connections] == [
        ("proxy.example", 8080, ("oauth2.googleapis.com", 443, expected_headers)),
        ("proxy.example", 8080, ("storage.googleapis.com", 443, expected_headers)),
    ]
    assert all("Proxy-Authorization" not in req[2] for req in google.requests)


@pytest.mark.parametrize(
    ("env_key", "no_proxy", "expected_tunnels"),
    [
        ("NO_PROXY", "oauth2.googleapis.com", [False, True]),
        ("no_proxy", "storage.googleapis.com", [True, False]),
        ("NO_PROXY", ".googleapis.com", [False, False]),
        ("NO_PROXY", "*", [False, False]),
    ],
)
def test_no_proxy_bypasses_matching_hosts(
    sync_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    no_proxy: str,
    expected_tunnels: list[bool],
) -> None:
    _write_inputs(sync_repo)
    _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv(env_key, no_proxy)
    google = _GoogleEndpoint()
    google.upload_statuses = [200]
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == 0
    assert [c.tunnel is not None for c in google.connections] == expected_tunnels


def test_http_and_all_proxy_do_not_affect_https_requests(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_inputs(sync_repo)
    _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "http://http-proxy.example:8080")
    monkeypatch.setenv("ALL_PROXY", "http://all-proxy.example:8080")
    google = _GoogleEndpoint()
    google.upload_statuses = [200]
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == 0
    assert [c.host for c in google.connections] == [
        "oauth2.googleapis.com",
        "storage.googleapis.com",
    ]
    assert all(c.tunnel is None for c in google.connections)


def test_proxy_case_precedence_matches_stdlib(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_inputs(sync_repo)
    _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://upper.example:8080")
    monkeypatch.setenv("https_proxy", "http://lower.example:8081")
    google = _GoogleEndpoint()
    google.upload_statuses = [200]
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == 0
    assert [(c.host, c.port) for c in google.connections] == [
        ("lower.example", 8081),
        ("lower.example", 8081),
    ]


@pytest.mark.parametrize(
    "bad_proxy",
    [
        "proxy.example:8080",
        "http://",
        "http://:8080",
        "http://proxy.example:",
        "http://proxy.example:abc",
        "http://proxy.example:0",
        "http://proxy.example:65536",
        "https://dummy-user:dummy-pass@proxy.example:8443",
        "socks5://dummy-user:dummy-pass@proxy.example:1080",
        "http://proxy.example/path",
        "http://proxy.example?x=1",
        "http://proxy.example?",
        "http://proxy.example#fragment",
        "http://proxy.example#",
        "http://[invalid",
        "http://proxy.example:8080\n",
        "   ",
    ],
)
def test_invalid_proxy_url_fails_closed_without_leak(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch, bad_proxy: str
) -> None:
    _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", bad_proxy)
    google = _GoogleEndpoint()
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    with pytest.raises(GcsRequestError) as exc_info:
        fetch_access_token(sync_repo / "test-account.json")

    assert str(exc_info.value) == "Invalid or unsupported HTTPS proxy configuration"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    for secret in ("dummy-user", "dummy-pass", bad_proxy.strip()):
        if secret:
            assert secret not in str(exc_info.value)
    assert google.connections == []


def test_invalid_proxy_url_is_not_masked_by_no_proxy(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "socks5://proxy.example:1080")
    monkeypatch.setenv("NO_PROXY", "*")
    google = _GoogleEndpoint()
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    with pytest.raises(GcsRequestError, match="Invalid or unsupported HTTPS proxy"):
        fetch_access_token(sync_repo / "test-account.json")
    assert google.connections == []


def test_proxy_connect_failure_fails_closed_without_secret_leak(
    sync_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _write_inputs(sync_repo)
    _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://dummy-user:dummy-pass@proxy.example:8080")
    google = _GoogleEndpoint()
    google.tunnel_error = OSError("CONNECT denied for dummy-user:dummy-pass")
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    for secret in ("dummy-user", "dummy-pass", "proxy.example"):
        assert secret not in combined
    assert len(google.connections) == 1
    assert google.connections[0].host == "proxy.example"
    assert google.connections[0].closed is True


def test_proxy_upload_disconnect_resumes_through_proxy(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_inputs(sync_repo)
    _configure_key(sync_repo, monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    google = _GoogleEndpoint()
    google.upload_statuses = [0, 412]
    monkeypatch.setattr(http.client, "HTTPSConnection", google.connect)

    assert _invoke(monkeypatch, "--apply") == 1
    assert _invoke(monkeypatch, "--apply") == 0
    assert google.requests[3] == google.requests[1]
    assert all(c.host == "proxy.example" and c.port == 8080 for c in google.connections)
    assert [c.tunnel[0] for c in google.connections if c.tunnel is not None] == [
        "oauth2.googleapis.com",
        "storage.googleapis.com",
        "oauth2.googleapis.com",
        "storage.googleapis.com",
    ]


def test_preview_skips_invalid_proxy_validation(
    sync_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_inputs(sync_repo)
    (sync_repo / "orchestune.toml").write_text(
        'telemetry-bucket-uri = "gs://test-bucket"\n'
        'telemetry-key-path = "missing.json"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HTTPS_PROXY", "socks5://invalid-proxy:1080")
    assert _invoke(monkeypatch) == 0
