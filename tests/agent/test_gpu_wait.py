"""Shared GPU admission through a real turn and a loopback model with one attempt."""
import json
from unittest.mock import patch

import httpx
import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Raw, Text, write_hermes_home


def _agent(tmp_path, monkeypatch, primary, model="ninfer"):
    from run_agent import AIAgent

    home = write_hermes_home(tmp_path / ".hermes", primary.base_url)
    config = home / "config.yaml"
    config.write_text(config.read_text().replace(
        "  api_max_retries: 1",
        "  api_max_retries: 1\n  auto_recovery_cycles: 0\n"
        "  ninfer_gpu_wait:\n    controller_url: http://127.0.0.1:8092\n"
        "    comfy_urls: [http://127.0.0.1:8189]",
    ))
    monkeypatch.setenv("HERMES_HOME", str(home))
    return AIAgent(model=model, provider="custom", base_url=primary.base_url, api_key="fake-key",
                   quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["memory"])


@pytest.mark.parametrize("error", [
    None,
    {"code": "gpu_pressure", "message": "Insufficient GPU memory during startup"},
    {"code": "auth_unavailable", "message": 'no auth available (last upstream error: {"code": "gpu_busy"})'},
])
def test_busy_queue_then_vram_wait_preserves_request_budget(tmp_path, monkeypatch, error):
    script = [Raw(body=json.dumps({"error": error}), status=503)] if error else []
    with FakeLLMServer([*script, Text("recovered")]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary)
        probes = []
        calls_at_wait = []
        queue = iter([2, 1, 0, 0])
        plans = iter([httpx.Response(503, json={"error": {"message": "GPU busy: No safe context fits below limit"}}),
                      httpx.Response(200, json={"context_tokens": 131072})])

        def get(client, url, **kwargs):
            path = httpx.URL(url).path
            probes.append(path)
            if path == "/prompt":
                left = 0 if error and not primary.main_requests() else next(queue)
                return httpx.Response(200, json={"exec_info": {"queue_remaining": left}})
            if path == "/status":
                return httpx.Response(200, json={"loaded": not primary.main_requests() and bool(error),
                                                 "auto_load_on_request": True})
            assert path == "/plan"
            return next(plans)

        def wait(*args, **kwargs):
            calls_at_wait.append(len(primary.main_requests()))

        with patch.object(httpx.Client, "get", get), \
                patch("agent.turn_recovery.interruptible_backoff_sleep", wait), \
                patch.object(agent, "_emit_diagnostic_status") as notices:
            result = agent.run_conversation("hello")
        assert calls_at_wait == [int(bool(error))] * 3
        assert result["final_response"] == "recovered"
        assert len(primary.main_requests()) == 1 + int(bool(error))
        assert probes.count("/plan") == 2
        assert sum("ComfyUI" in str(call) for call in notices.call_args_list) == 1


def test_cancel_while_comfy_busy_never_calls_model(tmp_path, monkeypatch):
    with FakeLLMServer([Text("unexpected")]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary)

        def busy(client, url, **kwargs):
            agent._interrupt_requested = True
            return httpx.Response(200, json={"exec_info": {"queue_remaining": 1}})

        with patch.object(httpx.Client, "get", busy):
            result = agent.run_conversation("hello")
        assert result.get("interrupted")
        assert primary.main_requests() == []


@pytest.mark.parametrize("model", ["ninfer", "another-model"])
def test_unavailable_monitors_do_not_block_or_leak_to_other_models(tmp_path, monkeypatch, model):
    with FakeLLMServer([Text("ok")]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary, model)
        with patch.object(httpx.Client, "get", side_effect=httpx.ConnectError("offline")) as probe:
            result = agent.run_conversation("hello")
        assert result["final_response"] == "ok"
        assert probe.call_count == (2 if model == "ninfer" else 0)
        assert len(primary.main_requests()) == 1
