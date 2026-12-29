"""Pure helpers for extracting, masking, and formatting failure diagnostics (#2523).

This module is dependency free (L0) so both integrator steps and dispatch
reporting layers can safely normalize exceptions without introducing cycles.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Sequence
from typing import Any

_REDACTED = "[REDACTED]"
_TRUNCATED_SUFFIX = "... [truncated]"

_SECRET_FLAG_NAMES = frozenset(
    {
        "--token",
        "-token",
        "--password",
        "--passwd",
        "--secret",
        "--api-key",
        "--auth-token",
        "--access-token",
        "--refresh-token",
        "--private-key",
    }
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # GitHub personal / app / OAuth tokens
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]+\b"), _REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]+\b"), _REDACTED),
    # Embedded credentials in URLs (e.g. https://user:token@github.com)
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), rf"\1{_REDACTED}@"),
    # Authorization headers (Bearer / Token / Basic)
    (
        re.compile(r"(?i)(\bauthorization\s*[:=]\s*(?:bearer|token|basic)\s+)\S+"),
        rf"\1{_REDACTED}",
    ),
    (
        re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._\-+/=]{8,}"),
        rf"\1{_REDACTED}",
    ),
    # CLI flags with inline = or space separator
    (
        re.compile(
            r"(?i)(--?(?:token|password|passwd|secret|api-key|auth-token|access-token|refresh-token|private-key))(\s*=\s*|\s+)([^\s'\"]+|'[^']*'|\"[^\"]*\")"
        ),
        rf"\1\2{_REDACTED}",
    ),
    # Quoted inline CLI flag=value in repr of cmd list
    (
        re.compile(
            r"(?i)(['\"])(--?(?:token|password|passwd|secret|api-key|auth-token|access-token|refresh-token|private-key)=)([^'\"]*)\1"
        ),
        rf"\1\2{_REDACTED}\1",
    ),
    # Quoted comma-separated CLI flag/value pairs (e.g. repr of cmd list)
    (
        re.compile(
            r"(?i)(['\"]--?(?:token|password|passwd|secret|api-key|auth-token|access-token|refresh-token|private-key)['\"]\s*,\s*)(['\"])([^'\"]+)\2"
        ),
        rf"\1\2{_REDACTED}\2",
    ),
    # Key=value or key: value pairs (quoted values may contain whitespace)
    (
        re.compile(
            r"(?i)\b(token|api[_-]?key|secret|password|passwd|auth[_-]?token|access[_-]?token|refresh[_-]?token|private[_-]?key)\s*([=:])\s*(['\"])([^\r\n]*?)\3"
        ),
        rf"\1\2\3{_REDACTED}\3",
    ),
    (
        re.compile(
            r"(?i)\b(token|api[_-]?key|secret|password|passwd|auth[_-]?token|access[_-]?token|refresh[_-]?token|private[_-]?key)\s*([=:])\s*([^\s'\"]+)"
        ),
        rf"\1\2{_REDACTED}",
    ),
)


def redact_diagnostic_text(text: str) -> str:
    """Redact common credentials, tokens, and auth headers from diagnostic text."""
    masked = text
    for pattern, replacement in _SECRET_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


def truncate_text(text: str, *, max_chars: int = 1000) -> str:
    """Normalize line endings and bound text length to ``max_chars``."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized) <= max_chars:
        return normalized
    if max_chars <= len(_TRUNCATED_SUFFIX):
        return normalized[:max_chars]
    return normalized[: max_chars - len(_TRUNCATED_SUFFIX)] + _TRUNCATED_SUFFIX


def _decode_output(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _sanitize_command(
    cmd: Sequence[str] | str | None, *, max_chars: int = 500
) -> str | None:
    if cmd is None:
        return None
    if isinstance(cmd, str):
        return truncate_text(redact_diagnostic_text(cmd), max_chars=max_chars)
    sanitized_args: list[str] = []
    redact_next = False
    for item in cmd:
        arg = str(item)
        if redact_next:
            sanitized_args.append(_REDACTED)
            redact_next = False
            continue
        if arg.lower() in _SECRET_FLAG_NAMES:
            sanitized_args.append(arg)
            redact_next = True
            continue
        flag, sep, _val = arg.partition("=")
        if sep and flag.lower() in _SECRET_FLAG_NAMES:
            sanitized_args.append(f"{flag}={_REDACTED}")
            continue
        sanitized_args.append(redact_diagnostic_text(arg))
    return truncate_text(
        redact_diagnostic_text(shlex.join(sanitized_args)), max_chars=max_chars
    )


def _iter_exception_chain(exc: BaseException, *, limit: int = 4) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < limit:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _populate_process_error_diagnostics(
    diag: dict[str, Any],
    exc: BaseException,
    cpe: subprocess.CalledProcessError,
    *,
    max_message_chars: int,
    max_stderr_chars: int,
) -> None:
    command = _sanitize_command(cpe.cmd)
    if command is not None:
        diag["command"] = command
        if exc is cpe:
            diag["message"] = truncate_text(
                f"Command {command!r} returned non-zero exit status {int(cpe.returncode)}.",
                max_chars=max_message_chars,
            )
    diag["exit_code"] = int(cpe.returncode)
    stderr_text = truncate_text(
        redact_diagnostic_text(_decode_output(cpe.stderr)), max_chars=max_stderr_chars
    )
    if stderr_text:
        diag["stderr"] = stderr_text
        return
    stdout_text = truncate_text(
        redact_diagnostic_text(_decode_output(cpe.stdout)), max_chars=max_message_chars
    )
    if stdout_text:
        diag["stdout"] = stdout_text


def extract_failure_diagnostics(
    exc: BaseException,
    *,
    step: str | None = None,
    max_message_chars: int = 500,
    max_stderr_chars: int = 1000,
) -> dict[str, Any]:
    """Build a JSON-serializable, secret-masked diagnostic dict from an exception."""
    diag: dict[str, Any] = {
        "error_type": type(exc).__name__,
        "message": truncate_text(
            redact_diagnostic_text(str(exc)), max_chars=max_message_chars
        ),
    }
    if step:
        diag["step"] = step

    chain = _iter_exception_chain(exc)
    cpe = next(
        (item for item in chain if isinstance(item, subprocess.CalledProcessError)),
        None,
    )
    if cpe is not None:
        _populate_process_error_diagnostics(
            diag,
            exc,
            cpe,
            max_message_chars=max_message_chars,
            max_stderr_chars=max_stderr_chars,
        )
        return diag

    os_err = next((item for item in chain if isinstance(item, OSError)), None)
    if os_err is not None:
        if os_err.errno is not None:
            diag["errno"] = int(os_err.errno)
        if os_err.filename is not None:
            diag["filename"] = truncate_text(
                redact_diagnostic_text(str(os_err.filename)), max_chars=300
            )
        if os_err.strerror:
            diag["stderr"] = truncate_text(
                redact_diagnostic_text(os_err.strerror), max_chars=max_stderr_chars
            )
    return diag


def format_failure_summary(
    diag_or_exc: dict[str, Any] | BaseException,
    *,
    step: str | None = None,
    max_chars: int = 600,
) -> str:
    """Format a concise single-line summary for logs, progress events, and errors."""
    diag = (
        extract_failure_diagnostics(diag_or_exc, step=step)
        if isinstance(diag_or_exc, BaseException)
        else diag_or_exc
    )
    parts: list[str] = []
    step_name = diag.get("step") or step
    if step_name:
        parts.append(f"[{step_name}]")
    error_type = diag.get("error_type", "Error")
    message = str(diag.get("message", "")).replace("\n", " ").strip()
    parts.append(f"{error_type}: {message}" if message else str(error_type))
    if diag.get("command"):
        parts.append(f"cmd={diag['command']}")
    if diag.get("exit_code") is not None:
        parts.append(f"exit_code={diag['exit_code']}")
    if diag.get("errno") is not None:
        parts.append(f"errno={diag['errno']}")
    if diag.get("stderr"):
        stderr_line = " ".join(str(diag["stderr"]).split())
        parts.append(f"stderr={truncate_text(stderr_line, max_chars=240)}")
    return truncate_text(" ".join(parts), max_chars=max_chars)
