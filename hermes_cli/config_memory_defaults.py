"""Persistent memory defaults, including opt-in install-wide user profiles."""

DEFAULT_MEMORY_CONFIG = {
    "memory_enabled": True,
    "user_profile_enabled": True,
    "shared_user_profile": False,  # Root opt-in: one USER.md and limit for local profiles.
    "prefetch_spill_enabled": False,  # External recall opt-in to hooks.output_spill.
    # Approval gate for memory writes on BOTH foreground turns and the background review fork.
    # true = foreground writes prompt inline; background writes are staged (/memory
    # pending|approve <id>|reject <id>). To disable memory: memory_enabled.
    "write_approval": False,
    "memory_char_limit": 2200,   # ~800 tokens at 2.75 chars/token
    "user_char_limit": 1375,     # ~500 tokens at 2.75 chars/token
    # Periodic built-in memory review; 0 when an external provider auto-extracts.
    "nudge_interval": 10,
    # One external provider: bundled (retaindb, byterover) or catalog-installed (honcho,
    # hindsight, supermemory, mem0, openviking, holographic). Empty = built-in only.
    "provider": "",
}
