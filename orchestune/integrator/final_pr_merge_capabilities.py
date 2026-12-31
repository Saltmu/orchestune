"""C6a ruleset capability re-verification for guarded final PR merges."""

from __future__ import annotations

from collections.abc import Sequence

from orchestune.forge import Forge

EVIDENCE_GATE_CHECK_NAME = "orchestune/evidence-gate"


def recheck_c6a_capabilities(
    forge: Forge,
    base_branch: str,
    *,
    mechanism: str = "",
    required_checks: Sequence[str] = (),
) -> tuple[bool, str | None]:
    """Re-verify C6a ruleset protections immediately before authorizing a merge."""
    inspector = getattr(forge, "inspect_merge_protection_capabilities", None)
    if not callable(inspector):
        return False, "capability_inspector_missing"
    try:
        caps = inspector(base_branch)
    except Exception:  # noqa: BLE001 - boundary: fail closed on protection lookup errors
        return False, "capability_inspection_failed"
    observed = set(getattr(caps, "required_status_checks", ()) or ())
    expected = set(required_checks)
    if "evidence-gate" in mechanism:
        expected.add(EVIDENCE_GATE_CHECK_NAME)
    checks = (
        (getattr(caps, "source", None) == "ruleset", "protection_not_ruleset"),
        (not getattr(caps, "errors", ("missing",)), "protection_errors_present"),
        (bool(getattr(caps, "requires_pull_request", False)), "pr_not_required"),
        (bool(getattr(caps, "non_fast_forward_blocked", False)), "non_ff_allowed"),
        (bool(getattr(caps, "deletion_blocked", False)), "deletion_allowed"),
        (
            bool(getattr(caps, "strict_required_status_checks", False)),
            "strict_checks_disabled",
        ),
        (bool(observed), "required_checks_missing"),
        (expected.issubset(observed), "required_evidence_gate_missing"),
        (bool(getattr(caps, "is_unbypassable", False)), "protection_bypassable"),
    )
    for ok, reason in checks:
        if not ok:
            return False, reason
    return True, None
