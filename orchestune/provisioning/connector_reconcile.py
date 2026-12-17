"""L2 pure v2 connector provisioning reconciliation facade.

Legacy v1 permissive decoders (``load_connector_plan_from_dict``,
``observation_from_dict``) were removed in #2548 C (#2551).
All JSON inputs must pass through ``connector_envelope`` strict decoders.
"""

from __future__ import annotations

from orchestune.provisioning.connector_validation_flow import (
    RECONCILE_RESULT_KIND,
    ConnectorNextActionV2,
    ConnectorReconcileResultV2,
    make_stopped_reconcile_result,
    reconcile_connector_envelopes_v2,
)

reconcile_connector_provision = reconcile_connector_envelopes_v2

__all__ = (
    "RECONCILE_RESULT_KIND",
    "ConnectorNextActionV2",
    "ConnectorReconcileResultV2",
    "make_stopped_reconcile_result",
    "reconcile_connector_envelopes_v2",
    "reconcile_connector_provision",
)
