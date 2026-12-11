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

pytestmark = pytest.mark.integration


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

    def connect(self, host: str, *, timeout: int) -> _Connection:
        assert timeout > 0
        return _Connection(self, host)


class _Connection:
    def __init__(self, endpoint: _GoogleEndpoint, host: str) -> None:
        self.endpoint = endpoint
        self.host = host

    def request(
        self, method: str, path: str, *, body: bytes, headers: dict[str, str]
    ) -> None:
        assert method == "POST"
        self.endpoint.requests.append((self.host, path, headers, body))

    def getresponse(self) -> _Response:
        if self.host == "oauth2.googleapis.com":
            return _Response(200, b'{"access_token":"test-token"}')
        status = self.endpoint.upload_statuses.pop(0)
        if status == 0:
            raise http.client.RemoteDisconnected("response lost")
        return _Response(status)

    def close(self) -> None:
        pass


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
