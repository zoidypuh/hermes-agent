"""A resized model must change a live agent's compression budget before inference."""
import json
from types import SimpleNamespace

import pytest

from agent.context_compressor import ContextCompressor
from agent.context_window_refresh import refresh_configured_context_window
from agent.turn_truncation import _prompt_filled_window


def _agent():
    compressor = ContextCompressor(model='fixture-model', provider='custom:fixture',
                                   config_context_length=131072, max_tokens=8192,
                                   quiet_mode=True)
    return SimpleNamespace(model='fixture-model', provider='custom:fixture',
                           context_compressor=compressor, api_mode='chat_completions')


def _config(home, context, pin=None):
    # JSON is valid YAML; use the real profile-scoped, mtime-aware config reader.
    (home / 'config.yaml').write_text(json.dumps({
        'model': {'context_length': pin},
        'model_overrides': {'custom:fixture': {'fixture-model': {'context_window': context}}},
    }))


def test_live_budget_tracks_resize_but_preserves_provider_stepdown(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    agent = _agent()
    before = agent.context_compressor.threshold_tokens
    _config(tmp_path, 98304)
    refresh_configured_context_window(agent)
    assert agent.context_compressor.context_length == 98304
    assert agent.context_compressor.threshold_tokens < before
    assert agent.context_compressor.should_compress(96967)
    agent.context_compressor.context_length = 65536  # provider reports a smaller runtime cap
    refresh_configured_context_window(agent)
    assert agent.context_compressor.context_length == 65536
    _config(tmp_path, 114688)  # a subsequent explicit resize may grow it again
    refresh_configured_context_window(agent)
    assert agent.context_compressor.context_length == 114688


def test_live_override_does_not_replace_explicit_pin(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    agent = _agent()
    _config(tmp_path, 98304, pin=131072)
    refresh_configured_context_window(agent)
    assert agent.context_compressor.context_length == 131072


@pytest.mark.parametrize('prompt,completion,filled', [(96967, 1338, True), (80000, 8192, False)])
def test_length_finish_distinguishes_context_capacity_from_output_cap(prompt, completion, filled):
    agent = SimpleNamespace(context_compressor=SimpleNamespace(context_length=98304),
                            provider='custom:fixture', api_mode='chat_completions')
    response = SimpleNamespace(usage={'prompt_tokens': prompt, 'completion_tokens': completion,
                                     'total_tokens': prompt + completion})
    assert bool(_prompt_filled_window(agent, response)) is filled
