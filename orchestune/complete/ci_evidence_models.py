"""Versioned CI evidence models, exceptions, constants, and raw JSON validation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypedDict, cast

CI_EVIDENCE_FILENAME = "ci_evidence.json"
CURRENT_SCHEMA_VERSION = 2
CI_MODE_FULL = "full"
CI_MODE_FAST = "fast"
VALID_CI_MODES: frozenset[str] = frozenset({CI_MODE_FULL, CI_MODE_FAST})

_REQUIRED_EVIDENCE_FIELDS: tuple[str, ...] = (
    "head_sha",
    "base_sha",
    "succeeded",
    "ci_definition_digest",
    "lockfile_digest",
    "os",
    "architecture",
    "python_version",
    "started_at",
    "completed_at",
    "exit_code",
    "status",
    "worktree_clean",
    "tree_sha",
    "ci_mode",
    "coverage_enforced",
    "quint_executed",
    "selection_basis",
)

_REQUIRED_SELECTION_BASIS_KEYS: tuple[str, ...] = (
    "base_sha",
    "changed_files_digest",
    "fallback_to_full",
    "selected_test_count",
    "contract_suite_count",
)


class CiEvidenceError(ValueError):
    """Base error for CI evidence validation and execution failures."""


class CiEvidenceMissingError(CiEvidenceError):
    """Raised when CI evidence does not exist."""


class CiEvidenceInvalidError(CiEvidenceError):
    """Raised when CI evidence is corrupt, partial, or has an invalid/unknown schema."""


class CiEvidenceMismatchError(CiEvidenceError):
    """Raised when CI evidence does not match the current HEAD, base, definition, or environment."""


class CiExecutionError(CiEvidenceError):
    """Raised when running local CI fails."""


class CiSelectionBasis(TypedDict):
    """Selection metadata recorded when local CI runs in fast mode."""

    base_sha: str
    changed_files_digest: str
    fallback_to_full: bool
    selected_test_count: int
    contract_suite_count: int


class CiEvidenceJson(TypedDict):
    """JSON object written by ``CiEvidence.to_dict`` and read by ``from_dict``."""

    head_sha: str
    base_sha: str
    succeeded: bool
    schema_version: int
    ci_definition_digest: str
    lockfile_digest: str
    os: str
    architecture: str
    python_version: str
    started_at: str
    completed_at: str
    exit_code: int
    status: str
    worktree_clean: bool
    tree_sha: str
    ci_mode: str
    coverage_enforced: bool
    quint_executed: bool
    selection_basis: CiSelectionBasis | None


class ActiveWorktreeEntry(TypedDict, total=False):
    """Fields read from one ``active_worktrees`` value. All may be absent."""

    base_ref: str
    base_sha: str
    worktree_path: str


@dataclass(frozen=True)
class CiEvidence:
    """Versioned evidence bound to a completion request."""

    head_sha: str
    base_sha: str
    succeeded: bool
    schema_version: int = CURRENT_SCHEMA_VERSION
    ci_definition_digest: str = ""
    lockfile_digest: str = ""
    os: str = ""
    architecture: str = ""
    python_version: str = ""
    started_at: str = ""
    completed_at: str = ""
    exit_code: int = 0
    status: str = "passed"
    worktree_clean: bool = True
    tree_sha: str = ""
    ci_mode: str = CI_MODE_FULL
    coverage_enforced: bool = True
    quint_executed: bool = True
    selection_basis: CiSelectionBasis | None = None

    def to_dict(self) -> CiEvidenceJson:
        """Serialize evidence to a dictionary."""
        return cast(CiEvidenceJson, asdict(self))

    @classmethod
    def from_dict(cls, data: object) -> CiEvidence:
        """Construct and validate CiEvidence from dictionary."""
        validated = validate_raw_evidence_data(data)
        return cls(
            head_sha=str(validated["head_sha"]),
            base_sha=str(validated["base_sha"]),
            succeeded=bool(validated["succeeded"]),
            schema_version=int(validated["schema_version"]),
            ci_definition_digest=str(validated["ci_definition_digest"]),
            lockfile_digest=str(validated["lockfile_digest"]),
            os=str(validated["os"]),
            architecture=str(validated["architecture"]),
            python_version=str(validated["python_version"]),
            started_at=str(validated["started_at"]),
            completed_at=str(validated["completed_at"]),
            exit_code=int(validated["exit_code"]),
            status=str(validated["status"]),
            worktree_clean=bool(validated["worktree_clean"]),
            tree_sha=str(validated["tree_sha"]),
            ci_mode=str(validated["ci_mode"]),
            coverage_enforced=bool(validated["coverage_enforced"]),
            quint_executed=bool(validated["quint_executed"]),
            selection_basis=validated["selection_basis"],
        )


@dataclass(frozen=True)
class CiRecordOptions:
    """Options and boundary constraints for recording CI evidence."""

    started_at: str | None = None
    completed_at: str | None = None
    exit_code: int = 0
    base_sha: str | None = None
    base_ref: str | None = None
    state_path: Path | str | None = None
    issue_number: int | str | None = None
    expected_head: str | None = None
    expected_tree: str | None = None
    ci_mode: str = CI_MODE_FULL
    coverage_enforced: bool = True
    quint_executed: bool = True
    selection_basis: CiSelectionBasis | None = None


def _validate_selection_basis(raw: object) -> CiSelectionBasis:
    if not isinstance(raw, dict):
        raise CiEvidenceInvalidError("selection_basis must be a dictionary")
    for key in _REQUIRED_SELECTION_BASIS_KEYS:
        if key not in raw:
            raise CiEvidenceInvalidError(
                f"Missing required selection_basis field: {key!r}"
            )
    if not isinstance(raw["base_sha"], str):
        raise CiEvidenceInvalidError("selection_basis.base_sha must be a string")
    if not isinstance(raw["changed_files_digest"], str):
        raise CiEvidenceInvalidError(
            "selection_basis.changed_files_digest must be a string"
        )
    if not isinstance(raw["fallback_to_full"], bool):
        raise CiEvidenceInvalidError(
            "selection_basis.fallback_to_full must be a boolean"
        )
    for count_key in ("selected_test_count", "contract_suite_count"):
        val = raw[count_key]
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise CiEvidenceInvalidError(
                f"selection_basis.{count_key} must be a non-negative integer"
            )
    return cast(CiSelectionBasis, raw)


def _validate_v2_mode_fields(data: dict[str, object]) -> None:
    ci_mode = data["ci_mode"]
    if not isinstance(ci_mode, str) or ci_mode not in VALID_CI_MODES:
        raise CiEvidenceInvalidError(f"Invalid ci_mode: {ci_mode!r}")
    if not isinstance(data["coverage_enforced"], bool):
        raise CiEvidenceInvalidError("coverage_enforced must be a boolean")
    if not isinstance(data["quint_executed"], bool):
        raise CiEvidenceInvalidError("quint_executed must be a boolean")

    if ci_mode == CI_MODE_FULL:
        if data["coverage_enforced"] is not True or data["quint_executed"] is not True:
            raise CiEvidenceInvalidError(
                "ci_mode 'full' requires coverage_enforced=True and quint_executed=True"
            )
        if data["selection_basis"] is not None:
            _validate_selection_basis(data["selection_basis"])
    elif ci_mode == CI_MODE_FAST:
        _validate_selection_basis(data["selection_basis"])


def validate_raw_evidence_data(data: object) -> CiEvidenceJson:
    """Validate raw JSON dictionary against the v2 CI evidence schema."""
    if not isinstance(data, dict):
        raise CiEvidenceInvalidError("Evidence payload must be a dictionary")
    schema_version = data.get("schema_version")
    if (
        not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version != CURRENT_SCHEMA_VERSION
    ):
        raise CiEvidenceInvalidError(
            f"Unsupported schema version: {schema_version!r} "
            f"(expected {CURRENT_SCHEMA_VERSION})"
        )
    for field_name in _REQUIRED_EVIDENCE_FIELDS:
        if field_name not in data:
            raise CiEvidenceInvalidError(
                f"Missing required evidence field: {field_name!r}"
            )
    exit_code = data["exit_code"]
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code != 0:
        raise CiEvidenceInvalidError(
            f"Evidence recorded non-zero exit code: {exit_code}"
        )
    if data["succeeded"] is not True:
        raise CiEvidenceInvalidError("Evidence succeeded flag is not True")
    if data["status"] not in ("passed", "success"):
        raise CiEvidenceInvalidError(f"Invalid evidence status: {data['status']!r}")
    _validate_v2_mode_fields(data)
    return cast(CiEvidenceJson, data)
