"""Resolve configured completion CI from the primary checkout."""

from pathlib import Path

from orchestune.claim.workspace import resolve_checkout_roots
from orchestune.complete.ci_evidence import CiExecutionError
from orchestune.config_contracts import ConfigError
from orchestune.config_schema import parse_ci_command, validate_toml_config
from orchestune.infra.repository_config import (
    LoadedRepositoryConfig,
    find_and_load_config_with_sources,
)


def _error_source_label(
    primary: Path,
    loaded: LoadedRepositoryConfig | None,
    exc: ConfigError,
    *,
    for_ci_command: bool,
) -> str:
    pyproject_path = primary / "pyproject.toml"
    local_path = primary / "orchestune.toml"
    exc_text = str(exc)
    if loaded is None:
        if str(pyproject_path) in exc_text:
            return str(pyproject_path)
        if str(local_path) in exc_text:
            return str(local_path)
        return str(local_path if local_path.exists() else pyproject_path)

    ci_source = loaded.source_for_key("ci_command")
    if ci_source is not None and (
        for_ci_command or "ci_command" in exc_text or "ci-command" in exc_text
    ):
        return str(primary / ci_source)
    if len(loaded.loaded_files) == 1:
        return str(primary / loaded.loaded_files[0])
    if len(loaded.loaded_files) > 1:
        return " / ".join(str(primary / name) for name in loaded.loaded_files)
    return str(pyproject_path)


def configured_ci_command(worktree_root: Path | str | None = None) -> list[str] | None:
    """Read operational settings without changing the command's worktree cwd."""
    primary, _ = resolve_checkout_roots(
        Path(worktree_root) if worktree_root is not None else Path.cwd()
    )
    loaded: LoadedRepositoryConfig | None = None
    for_ci_command = False
    try:
        loaded = find_and_load_config_with_sources(primary)
        config = validate_toml_config(loaded.config)
        if "ci_command" not in config:
            return None
        for_ci_command = True
        return parse_ci_command(config["ci_command"])
    except ConfigError as exc:
        source = _error_source_label(
            primary, loaded, exc, for_ci_command=for_ci_command
        )
        raise CiExecutionError(
            f"Invalid CI configuration in {source}: {exc}. Set ci-command to a command such as 'pytest' (under [tool.orchestune] for pyproject.toml)."
        ) from exc
