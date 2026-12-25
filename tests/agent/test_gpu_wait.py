"""Shared GPU admission through a real turn and a loopback model with one attempt."""
import json
from unittest.mock import patch

import httpx
import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Raw, Text, write_hermes_home


def _agent(tmp_path, monkeypatch, primary, model="ninfer", extra_config=""):
    # The test runner already activated dependencies; don't probe the real install.
    with patch('pm.environments.payload_venv', return_value=None):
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
            if path == '/system_stats':
                return httpx.Response(200, json={})
            if path == "/prompt":
                left = 0 if error and not primary.main_requests() else next(queue, 0)
                return httpx.Response(200, json={"exec_info": {"queue_remaining": left}})
            if path == "/status":
                # Once admitted, nInfer is resident on the retry preflight.
                loaded = (not primary.main_requests() and bool(error)) or probes.count('/plan') >= 2
                return httpx.Response(200, json={"loaded": loaded,
                                                 "auto_load_on_request": True})
            assert path == "/plan"
            return next(plans)

        def wait(*args, **kwargs):
            calls_at_wait.append(len(primary.main_requests()))

        with patch.object(httpx.Client, "get", get), \
                patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", wait), \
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
        assert probe.call_count == (3 if model == "ninfer" else 0)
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
                patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", wait), \
                patch.object(agent, "_emit_diagnostic_status") as notices:
            result = agent.run_conversation("hello")
        assert waits == [int(race)] * 2
        assert set(probes) == {"/prompt", "/system_stats"}
        assert result["final_response"] == "ready"
        assert len(primary.main_requests()) == 1 + int(race)
        assert "llama/glimmer" in str(notices.call_args_list[-1])


def _auto_config(tmp_path, base_url):
    return (
        f"    proxy_catalog: '{tmp_path / 'routes.yaml'}'\n"
        f"    proxy_urls: ['{base_url}']\n"
        "    gpu_servers: {'http://windows:1234/v1': lmstudio}\n"
        f"    restore_journal: '{tmp_path / 'pending.json'}'\n"
    )


def _catalog(tmp_path, alias):
    (tmp_path / "routes.yaml").write_text(
        "openai-compatibility:\n"
        "  - name: windows\n"
        "    prefix: lms\n"
        "    base-url: http://windows:1234/v1\n"
        f"    models: [{{name: local-raw, alias: {alias}}}]\n"
        "  - name: mac\n"
        "    prefix: lms\n"
        "    base-url: http://mac:1234/v1\n"
        "    models: [{name: remote-raw, alias: remote}]\n"
    )


def test_new_proxy_alias_waits_for_matching_gpu_model_only(tmp_path, monkeypatch):
    _catalog(tmp_path, "old-name")
    journal = tmp_path / "pending.json"
    with FakeLLMServer([Text("ready")]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary, "lms/new-name", _auto_config(tmp_path, primary.base_url))
        from agent.gpu_wait import _settings
        assert not _settings(agent)
        _catalog(tmp_path, "new-name")
        waits = []

        def wait(*args, **kwargs):
            waits.append(len(primary.main_requests()))
            assert len(waits) <= 2
            items = [{"engine": "lmstudio", "id": "another"}]
            if len(waits) == 1:
                items.append({"engine": "lmstudio", "id": "local-raw"})
            journal.write_text(json.dumps(items))

        def get(client, url, **kwargs):
            # A busy queue now also probes whether the LM Studio model is still resident.
            return httpx.Response(200, json={"exec_info": {"queue_remaining": int(not waits)}})

        with patch.object(httpx.Client, "get", get), patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", wait):
            result = agent.run_conversation("hello")
        assert waits == [0, 0]
        assert result["final_response"] == "ready"
        assert len(primary.main_requests()) == 1


def test_gpu_catalog_separates_hosts_and_handles_uncatalogued_handoffs(tmp_path):
    from types import SimpleNamespace

    import hermes_yaml as yaml

    from agent.gpu_wait import _settings

    _catalog(tmp_path, "local")
    proxy = "http://proxy:8327"
    cfg = yaml.safe_load(_auto_config(tmp_path, proxy))
    agent = SimpleNamespace(model="lms/remote", base_url=proxy + "/profile/v1", _ninfer_gpu_wait=cfg)
    journal = tmp_path / "pending.json"
    journal.write_text(json.dumps([{"engine": "lmstudio", "id": "lms/remote"},
                                   {"engine": "new-engine", "id": "custom-model"}]))
    assert not _settings(agent)
    agent.model = "custom-model"
    assert _settings(agent)["engine"] == "new-engine"
    journal.write_text("not yet valid JSON")
    assert not _settings(agent)
    agent.model = "local"
    assert _settings(agent)["engine"] == "lmstudio"
    agent.base_url = "http://proxy:83270/v1"
    assert not _settings(agent)
    agent.base_url = "http://windows:1234/v1"
    agent.model = "brand-new"
    assert _settings(agent)["engine"] == "lmstudio"
    agent.base_url = "http://mac:1234/v1"
    assert not _settings(agent)


# --- LAR-99: remote ComfyUI jobs must not park a model that is still resident ---

def _remote_config(tmp_path, engine_url, engine):
    return {
        "comfy_urls": ["http://127.0.0.1:8189"],
        "engine": engine,
        "identifiers": (),
        "restore_journal": str(tmp_path / "pending.json"),
        "gpu_servers": {engine_url: engine, "http://100.79.30.18:8092/v1": "ninfer"},
        "controller_url": "http://127.0.0.1:8092",
    }


@pytest.mark.parametrize("engine,url,ready_path,ready_body", [
    ("glimmer", "http://100.79.30.18:8094/v1", "/health", {"status": "ok"}),
    ("ninfer", "http://100.79.30.18:8092/v1", "/status", {"loaded": True}),
    ("lmstudio", "http://100.79.30.18:1234/v1", "/api/v0/models",
     {"data": [{"id": "qwen4-35b-a3b", "state": "loaded"}]}),
])
@pytest.mark.parametrize("resident", [True, False])
def test_comfy_queue_only_parks_when_local_model_is_unloaded(tmp_path, engine, url, ready_path, ready_body, resident):
    from agent.gpu_wait import _busy_reason

    config = _remote_config(tmp_path, url, engine)
    seen = []

    def get(client, path, **kwargs):
        seen.append(httpx.URL(path).path)
        if httpx.URL(path).path == "/prompt":
            return httpx.Response(200, json={"exec_info": {"queue_remaining": 1}})
        if httpx.URL(path).path == ready_path and resident:
            return httpx.Response(200, json=ready_body)
        raise httpx.ConnectError("unloaded")

    with httpx.Client() as client, patch.object(httpx.Client, "get", get):
        reason = _busy_reason(client, config)
    assert seen[0] == "/prompt" and ready_path in seen
    assert reason == ("" if resident else "ComfyUI is rendering or has queued jobs")


def test_restore_pending_does_not_park_a_model_that_is_already_loaded(tmp_path):
    from agent.gpu_wait import _busy_reason

    config = _remote_config(tmp_path, "http://100.79.30.18:8094/v1", "glimmer")
    journal = tmp_path / "pending.json"
    journal.write_text(json.dumps([{"engine": "glimmer", "id": "glimmer"}]))
    loaded = {"value": True}

    def get(client, path, **kwargs):
        if httpx.URL(path).path == "/prompt":
            return httpx.Response(200, json={"exec_info": {"queue_remaining": 0}})
        if httpx.URL(path).path == '/system_stats':
            return httpx.Response(200, json={})
        assert httpx.URL(path).path == "/health"
        if loaded["value"]:
            return httpx.Response(200, json={"status": "ok"})
        raise httpx.ConnectError("unloaded")

    with httpx.Client() as client, patch.object(httpx.Client, "get", get):
        assert _busy_reason(client, config) == ""
        loaded["value"] = False
        assert _busy_reason(client, config) == "ComfyUI has not finished restoring glimmer"


def test_glimmer_settings_carry_gpu_servers_for_residency_probe(tmp_path):
    from types import SimpleNamespace

    from agent.gpu_wait import _settings

    cfg = {"comfy_urls": ["http://127.0.0.1:8189"], "comfy_models": {"llama/glimmer": "glimmer"},
           "gpu_servers": {"http://100.79.30.18:8094/v1": "glimmer"}}
    agent = SimpleNamespace(model="llama/glimmer", base_url="http://127.0.0.1:8327/kira/v1", _ninfer_gpu_wait=cfg)
    assert _settings(agent)["gpu_servers"] == cfg["gpu_servers"]


def test_idle_comfy_allocation_parks_until_release(tmp_path, monkeypatch):
    with FakeLLMServer([Text('ready')]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary, 'llama/glimmer',
                       '    comfy_models: {llama/glimmer: glimmer}\n')
        waits = []

        def get(client, url, **kwargs):
            if httpx.URL(url).path == '/prompt':
                return httpx.Response(200, json={'exec_info': {'queue_remaining': 0}})
            assert httpx.URL(url).path == '/system_stats'
            device = dict(type='cuda', torch_vram_total=2**30, torch_vram_free=2**30 if waits else 0)
            return httpx.Response(200, json={'devices': [device]})

        def wait(*args, **kwargs):
            assert not waits and not primary.main_requests()
            waits.append(True)

        with patch.object(httpx.Client, 'get', get), \
                patch('agent.turn_interrupt_exit.interruptible_backoff_sleep', wait):
            result = agent.run_conversation('hello')
        assert waits == [True]
        assert len(primary.main_requests()) == 1
        assert result['final_response'] == 'ready'


@pytest.mark.parametrize('queued', [0, 1])
def test_allocated_comfy_memory_blocks_even_healthy_glimmer(tmp_path, queued):
    from agent.gpu_wait import _busy_reason
    config = _remote_config(tmp_path, 'http://glimmer/v1', 'glimmer')
    device = dict(type='cuda', torch_vram_total=2**30, torch_vram_free=0)
    replies = {'/prompt': {'exec_info': {'queue_remaining': queued}},
               '/system_stats': {'devices': [device]}, '/health': {'status': 'ok'}}

    def get(client, url, **kwargs):
        return httpx.Response(200, json=replies[httpx.URL(url).path])

    with patch.object(httpx.Client, 'get', get), httpx.Client() as client:
        assert _busy_reason(client, config) == 'ComfyUI is holding GPU memory'
        device['torch_vram_free'] = 2**30 - 64 * 1024**2
        assert not _busy_reason(client, config)
        device['torch_vram_free'] = None
        assert not _busy_reason(client, config)


@pytest.mark.parametrize("race", [False, True])
def test_glimmer_waits_through_health_gap(tmp_path, monkeypatch, race):
    config = ("    comfy_models: {llama/glimmer: glimmer}\n"
              "    gpu_servers: {'http://glimmer/v1': glimmer}\n")
    script = [Raw(body='{"error":{"message":"auth_unavailable"}}', status=503)] if race else []
    with FakeLLMServer([*script, Text("ready")]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary, "llama/glimmer", config)
        waits = []

        def get(client, url, **kwargs):
            path = httpx.URL(url).path
            if path == "/health":
                assert waits
                return httpx.Response(200, json={"status": "ok" if len(waits) >= 3 else "loading"})
            busy = not waits and (not race or bool(primary.main_requests()))
            device = dict(type="cuda", torch_vram_total=2**30, torch_vram_free=0 if busy else 2**30)
            return httpx.Response(200, json={"devices": [device], "exec_info": {"queue_remaining": 0}})

        def wait(*args, **kwargs):
            waits.append(len(primary.main_requests()))
            assert len(waits) <= 3

        with patch.object(httpx.Client, "get", get), \
                patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", wait):
            result = agent.run_conversation("hello")
        assert waits == [int(race)] * 3
        assert len(primary.main_requests()) == 1 + int(race)
        assert result["final_response"] == "ready"


@pytest.mark.parametrize('model', ['llama/glimmer', 'ninfer'])
@pytest.mark.parametrize('status', [200, 502])
def test_proxy_error_during_comfy_handoff_waits_without_charging_retry(tmp_path, monkeypatch, model, status):
    # The proxy can wrap a server failure in HTTP 200 with null choices.
    error = Raw(status=status, body=json.dumps({'choices': None, 'error': {'code': 503, 'message': 'model is loading'}}))
    with FakeLLMServer([error, Text('ready')]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary, model,
                       '    comfy_models: {llama/glimmer: glimmer}\n')
        agent._disable_streaming = status == 200
        waits, notices = [], []
        agent.status_callback = lambda kind, text: notices.append(text)

        def get(client, url, **kwargs):
            if httpx.URL(url).path == '/prompt':
                return httpx.Response(200, json={'exec_info': {'queue_remaining': 0}})
            held = bool(primary.main_requests()) and not waits
            device = dict(type='cuda', torch_vram_total=2**34, torch_vram_free=0 if held else 2**34)
            return httpx.Response(200, json={'devices': [device]})

        def wait(*args, **kwargs):
            waits.append((kwargs.get('activity_label'), len(primary.main_requests())))

        with patch.object(httpx.Client, 'get', get), \
                patch('agent.turn_interrupt_exit.interruptible_backoff_sleep', wait):
            result = agent.run_conversation('hello')
        assert waits == [('Waiting for GPU', 1)]
        assert result['final_response'] == 'ready'
        first, resumed = primary.main_requests()
        assert first['messages'] == resumed['messages']
        assert sum('ComfyUI' in text for text in notices) == 1
        assert not any('Invalid API response' in text for text in notices)


def test_ninfer_rechecks_comfy_when_gpu_taken_during_retry_backoff(tmp_path, monkeypatch):
    with FakeLLMServer([Raw(body='{"choices":null}'), Text('ready')]) as primary:
        agent = _agent(tmp_path, monkeypatch, primary)
        agent._disable_streaming = True
        agent._api_max_retries = 2
        waits = []

        def get(client, url, **kwargs):
            held = len(waits) == 1
            device = dict(type='cuda', torch_vram_total=2**34, torch_vram_free=0 if held else 2**34)
            return httpx.Response(200, json={'devices': [device], 'exec_info': {'queue_remaining': 0}})

        def wait(*args, **kwargs):
            waits.append((kwargs['activity_label'], len(primary.main_requests())))

        with patch.object(httpx.Client, 'get', get), \
                patch('agent.turn_interrupt_exit.interruptible_backoff_sleep', wait):
            result = agent.run_conversation('hello')
        assert waits == [('retry backoff (1/2)', 1), ('Waiting for GPU', 1)]
        assert result['final_response'] == 'ready'
        assert len(primary.main_requests()) == 2
