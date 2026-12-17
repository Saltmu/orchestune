"""L2 strict v2 parent mutation and manifest drift guard delegates.

Legacy v1 permissive parent/manifest guards were replaced by
``orchestune.provisioning.connector_validation`` in #2548 C (#2551).
"""

from __future__ import annotations

from orchestune.provisioning.connector_validation import (
    _allowed_prose_variants,
    _parse_manifest_blocks,
    _strip_manifest_exact,
    _validate_manifest_schema,
    build_connector_manifest,
    build_connector_manifest_body,
    check_parent_body_limit,
    preflight_parent_body_fit_v2,
)

__all__ = (
    "_allowed_prose_variants",
    "_parse_manifest_blocks",
    "_strip_manifest_exact",
    "_validate_manifest_schema",
    "build_connector_manifest",
    "build_connector_manifest_body",
    "check_parent_body_limit",
    "preflight_parent_body_fit_v2",
)
