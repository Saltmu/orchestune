"""L2 pure v2 connector provisioning verification facade.

Uses the single ``connector_validation`` entry point via
``verify_connector_envelopes_v2``; never emits write actions.
"""

from __future__ import annotations

from orchestune.provisioning.connector_validation_flow import (
    VERIFY_RESULT_KIND,
    ConnectorVerificationResultV2,
    make_incomplete_verify_result,
    verify_connector_envelopes_v2,
)

verify_connector_provision = verify_connector_envelopes_v2

__all__ = (
    "VERIFY_RESULT_KIND",
    "ConnectorVerificationResultV2",
    "make_incomplete_verify_result",
    "verify_connector_envelopes_v2",
    "verify_connector_provision",
)
