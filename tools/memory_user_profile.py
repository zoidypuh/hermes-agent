"""Explicit install-wide USER.md sharing; ordinary profiles remain isolated."""

from pathlib import Path


def shared_user_profile() -> tuple[Path, int] | None:
    from hermes_constants import get_default_hermes_root, get_hermes_home
    from hermes_cli.config_effective import load_user_config_effective

    home = get_hermes_home()
    root = get_default_hermes_root(home=home)
    settings = load_user_config_effective(root / "config.yaml", fail_closed=True).get("memory", {})
    if settings.get("shared_user_profile") is not True:
        return None
    # Only this installation's root and immediate named profiles participate.
    if home.resolve() != root.resolve() and home.resolve().parent != (root / "profiles").resolve():
        return None
    limit = int(settings.get("user_char_limit", 1375))
    if limit <= 0:
        raise ValueError("Shared user_char_limit must be positive")
    return (root / "memories" / "USER.md").resolve(), limit


def user_profile_path(fallback: Path) -> Path:
    shared = shared_user_profile()
    return shared[0] if shared else fallback
