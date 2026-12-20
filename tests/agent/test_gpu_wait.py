"""Shared GPU admission through a real turn and a loopback model with one attempt."""
import json
from unittest.mock import patch

import httpx
import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Raw, Text, write_hermes_home


def _agent(tmp_path, monkeypatch, primary, model="ninfer", extra_config=""):
    from run_agent import AIAgent

    home = write_hermes_home(tmp_path / ".hermes", primary.base_url)
    config = home / "config.yaml"
    config.write_text(config.read_text().replace(
        "  api_max_retries: 1",
        "  api_max_retries: 1\n  auto_recovery_cycles: 0\n"
        "  ninfer_gpu_wait:\n    controller_url: http://127.0.0.1:8092\n"
        "    comfy_urls: [http://127.0.0.1:8189]\n" + extra_config,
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


@pytest.mark.parametrize("race", [False, True])
def test_shared_model_waits_until_its_own_restore_finishes(tmp_path, monkeypatch, race):
    journal = tmp_path / "pending.json"
    config = (
        "    comfy_models: {llama/glimmer: glimmer}\n"
        f"    restore_journal: '{journal}'\n"
    )
    error = {"error": {"message": "dial tcp: connect: connection refused"}}
    script = [Raw(body=json.dumps(error), status=502)] if race else []
    with FakeLLMServer([*script, Text("ready")]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary, "llama/glimmer", config)
        waits = []
        probes = []

        def get(client, url, **kwargs):
            probes.append(httpx.URL(url).path)
            busy = not waits and (not race or bool(primary.main_requests()))
            return httpx.Response(200, json={"exec_info": {"queue_remaining": int(busy)}})

        def wait(*args, **kwargs):
            waits.append(len(primary.main_requests()))
            # Once the queue drains, the server may still be restoring. An unrelated
            # engine in the same journal must never hold this model.
            assert len(waits) <= 2
            engine = "glimmer" if len(waits) == 1 else "ninfer"
            journal.write_text(json.dumps([{"engine": engine}]))

        with patch.object(httpx.Client, "get", get), \
                patch("agent.turn_recovery.interruptible_backoff_sleep", wait), \
                patch.object(agent, "_emit_diagnostic_status") as notices:
            result = agent.run_conversation("hello")
        assert waits == [int(race)] * 2
        assert set(probes) == {"/prompt"}
        assert result["final_response"] == "ready"
        assert len(primary.main_requests()) == 1 + int(race)
        assert "llama/glimmer" in str(notices.call_args_list[-1])
