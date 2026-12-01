"""Adopt edited per-model capacity metadata before choosing compression budgets."""
import logging
from typing import Any

logger = logging.getLogger(__name__)


def refresh_configured_context_window(agent: Any) -> None:
    """Refresh explicit model overrides, without probing or changing prompt history.

    Runtime managers can resize a loaded model and update model_overrides while
    a long agent turn is running. Compressor instances otherwise keep the old
    capacity forever. A provider-proven smaller window stays in force until the
    configured value actually changes; unrelated config edits cannot inflate it.
    """
    from agent.models_dev import _override_context_window
    from hermes_cli.config import load_config_readonly

    provider, model = getattr(agent, 'provider', ''), getattr(agent, 'model', '')
    compressor = getattr(agent, 'context_compressor', None)
    if not provider or not model or compressor is None or getattr(agent, '_persist_disabled', False):
        return
    config = load_config_readonly()
    pin = (config.get('model') or {}).get('context_length')
    if isinstance(pin, int) and not isinstance(pin, bool) and pin > 0:
        return  # Global explicit pins keep their documented precedence.
    target = _override_context_window(provider, model)
    if target is None or target <= 0:
        return
    key = (provider, model, target)
    previous = getattr(agent, '_context_window_override_seen', None)
    current = getattr(compressor, 'raw_context_length', None) or compressor.context_length
    if not isinstance(current, int) or isinstance(current, bool):
        return
    if previous == key:
        return
    if target == current or (previous is None and target > current):
        agent._context_window_override_seen = key
        return
    compressor.update_model(model, target, base_url=getattr(agent, 'base_url', '') or '',
                            api_key=getattr(agent, 'api_key', '') or '', provider=provider,
                            api_mode=getattr(agent, 'api_mode', '') or '')
    agent._context_window_override_seen = key
    logger.info('Configured context capacity changed for %s: %s -> %s tokens', model, current, target)
