"""llama.cpp output parser failures through an OpenAI-compatible proxy."""
import json
from unittest.mock import patch

import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Raw, Text, ToolCall, _chunk, write_hermes_home


MESSAGE = 'The model produced output that does not match the expected peg-native format.'
ERROR = {'error': {'message': MESSAGE, 'code': 500, 'type': 'server_error'}}
STREAM = Raw('data: ' + json.dumps(ERROR) + '\n\n', content_type='text/event-stream')
EMBEDDED = Raw(json.dumps({'choices': None, **ERROR}))


def _agent(tmp_path, monkeypatch, server):
    with patch('pm.environments.payload_venv', return_value=None):
        from run_agent import AIAgent
    home = write_hermes_home(tmp_path / 'home', server.base_url)
    config = home / 'config.yaml'
    config.write_text(config.read_text().replace('api_max_retries: 1', 'api_max_retries: 5'))
    monkeypatch.setenv('HERMES_HOME', str(home))
    return AIAgent(model='llama/glimmer', provider='custom', base_url=server.base_url,
                   api_key='fake-key', quiet_mode=True, skip_context_files=True,
                   skip_memory=True, enabled_toolsets=['memory'])


@pytest.mark.parametrize('stream', [True, False])
def test_parser_failure_is_bounded(tmp_path, monkeypatch, stream):
    with FakeLLMServer([STREAM if stream else EMBEDDED] * 10) as server:
        agent = _agent(tmp_path, monkeypatch, server)
        agent._disable_streaming = not stream
        with patch('agent.turn_interrupt_exit.interruptible_backoff_sleep', return_value=None) as wait:
            result = agent.run_conversation('hello')
        requests = server.main_requests()
        assert len(requests) == 2
        assert all(bool(r.get('stream')) == stream for r in requests)
        assert requests[1]['parallel_tool_calls'] is False
        assert requests[0]['tools'] == requests[1]['tools']
        assert requests[0]['messages'] == requests[1]['messages']
        assert result['failure_retryable'] is False
        assert 'peg-native' in result['final_response']
        assert 'rate limit' not in result['final_response'].lower()
        assert 'rate-limit' not in result['final_response'].lower()
        wait.assert_not_called()


def test_repaired_request_can_call_tool(tmp_path, monkeypatch):
    with FakeLLMServer([STREAM, ToolCall('memory', {'action': 'add', 'target': 'memory',
                                                    'content': 'synthetic test'}), Text('ok')]) as server:
        agent = _agent(tmp_path, monkeypatch, server)
        result = agent.run_conversation('hello')
        first, repaired, following = server.main_requests()
        assert repaired['parallel_tool_calls'] is False
        assert repaired['tools'] == first['tools']
        assert following['messages'][-1]['role'] == 'tool'
        assert following.get('parallel_tool_calls') == first.get('parallel_tool_calls')
        assert result['final_response'] == 'ok'


def test_delivered_text_is_never_replayed_or_continued(tmp_path, monkeypatch):
    delta = _chunk({'role': 'assistant', 'content': 'partial answer'})
    partial = Raw('data: ' + json.dumps(delta) + '\n\n' + STREAM.body, content_type=STREAM.content_type)
    with FakeLLMServer([partial, Text('unexpected')]) as server:
        agent = _agent(tmp_path, monkeypatch, server)
        seen = []
        result = agent.run_conversation('hello', stream_callback=seen.append)
        assert len(server.main_requests()) == 1
        assert ''.join(seen).count('partial answer') == 1
        assert result['partial'] and result['failure_retryable'] is False
        assert 'peg-native' in result['final_response']


def test_other_model_does_not_get_glimmer_repair(tmp_path, monkeypatch):
    with FakeLLMServer([STREAM, Text('unexpected')]) as server:
        agent = _agent(tmp_path, monkeypatch, server)
        agent.model = 'other-model'
        result = agent.run_conversation('hello')
        assert len(server.main_requests()) == 1
        assert result['failure_reason'] == 'format_error'


@pytest.mark.parametrize('override', [{'parallel_tool_calls': False}, {'parallel_tool_calls': True},
                                     {'extra_body': {'parallel_tool_calls': False}}, {'tool_choice': 'none'},
                                     {'tools': []}])
def test_no_repair_if_tools_disabled_or_parallelism_explicit(tmp_path, monkeypatch, override):
    from agent import turn_api_request

    build = turn_api_request.build_planned_kwargs
    # The fake server categorizes requests without tools as auxiliary.
    with FakeLLMServer([STREAM, Text('unexpected')], aux=[STREAM]) as server:
        agent = _agent(tmp_path, monkeypatch, server)
        monkeypatch.setattr(turn_api_request, 'build_planned_kwargs', lambda *args: build(*args) | override)
        result = agent.run_conversation('hello')
        requests = server.aux_requests() if override.get('tools') == [] else server.main_requests()
        assert len(requests) == 1
        assert result['failure_reason'] == 'format_error'
