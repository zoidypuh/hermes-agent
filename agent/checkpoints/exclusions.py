"""Profile-local extension rules for checkpoint roots and their subdirectories."""
from __future__ import annotations

from pathlib import Path
import re

from hermes_cli.config import load_config_readonly
from hermes_cli.config_backend import ConfigBackendUnavailable


def excluded_extensions(working_dir: str | Path) -> tuple[str, ...]:
    """Use the nearest configured ancestor. Never pass arbitrary config text as a git glob."""
    try:
        config = load_config_readonly().get("checkpoints")
    except ConfigBackendUnavailable as exc:
        raise OSError("Cannot load checkpoint exclusions") from exc
    rules = config.get("exclude_extensions_by_project") if isinstance(config, dict) else None
    if not isinstance(rules, dict) or not rules:
        return ()
    root = Path(working_dir).resolve()
    for directory in (root, *root.parents):
        values = rules.get(str(directory))
        if isinstance(values, list):
            return tuple(sorted({
                value.lower() for value in values
                if isinstance(value, str) and re.fullmatch(r"\.[A-Za-z0-9][A-Za-z0-9_-]*", value)
            }))
    return ()


def extension_pathspecs(working_dir: str | Path, *, exclude: bool) -> list[str]:
    """Positive matches clean a seeded index. Negative matches protect the worktree."""
    magic = "exclude,icase,glob" if exclude else "icase,glob"
    return [f":({magic})**/*{suffix}" for suffix in excluded_extensions(working_dir)]
