"""Shared subprocess environment helper for local trial execution (#2577)."""

from __future__ import annotations

import os
from collections.abc import Mapping

PYTHONDONTWRITEBYTECODE_ENV = "PYTHONDONTWRITEBYTECODE"


def build_local_process_env(
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a copy of the environment with Python bytecode writing disabled."""
    source = os.environ if base_env is None else base_env
    env = dict(source)
    env[PYTHONDONTWRITEBYTECODE_ENV] = "1"
    return env
