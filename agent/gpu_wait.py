"""Opt-in, read-only admission checks for model servers sharing a GPU with ComfyUI."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from agent import turn_interrupt_exit
from agent.gpu_routes import pending_models, resolve_route
from agent.turn_recovery_autorecover import stop_hint


@dataclass(frozen=True)
class GPUWait:
    action: str = "fallthrough"
    result: dict[str, Any] | None = None


def _settings(agent: Any) -> dict:
    config = getattr(agent, "_ninfer_gpu_wait", None)
    if not isinstance(config, dict):
        return {}
    model = getattr(agent, "model", "")
    if not isinstance(model, str) or not model:
        return {}
    if model == "ninfer":
        return config
    models = config.get("comfy_models")
    engine = models.get(model) if isinstance(models, dict) else None
    identifiers = ()
    if not isinstance(engine, str) or not engine.strip():
        route = resolve_route(config, getattr(agent, "base_url", ""), model)
        if route is None:
            return {}
        if route.engine == "ninfer":
            return config
        engine, identifiers = route.engine, route.identifiers
    # nInfer's load lock is independent of other servers on the same GPU.
    return {"comfy_urls": config.get("comfy_urls"), "engine": engine, "identifiers": identifiers,
            "restore_journal": config.get("restore_journal"), "gpu_servers": config.get("gpu_servers")}


def _restore_pending(config: dict, engine: str) -> bool:
    identifiers = config.get("identifiers", ())
    for entry in pending_models(config.get("restore_journal")):
        if entry.engine == engine and (not identifiers or not entry.identifiers
                                       or any(name in identifiers for name in entry.identifiers)):
            return True
    return False


def _gpu_pressure(text: str) -> bool:
    return any(marker in text.lower() for marker in (
        "gpu_busy", "gpu_pressure", "gpu compute busy:", "no safe context fits",
        "insufficient gpu memory during startup", "load_cooldown", "gpu recovery: retry in",
    ))


def gpu_refusal(agent: Any, error: Exception) -> bool:
    status = getattr(error, "status_code", None)
    if status not in (None, 500, 502, 503, 504) or not (config := _settings(agent)):
        return False
    # CLIProxy can wrap a JSON upstream error in an auth_unavailable message.
    text = f"{error} {getattr(error, 'body', '')}".lower()
    if status == 503 and _gpu_pressure(text):
        return True
    # A shared server can exit between admission and the proxy connecting.
    # Only bypass the streaming replay when contention is actually confirmed.
    with httpx.Client(timeout=1.5, trust_env=False) as client:
        return bool(_busy_reason(client, config))


def _get(client: httpx.Client, base: str, path: str) -> dict:
    try:
        response = client.get(base.rstrip("/") + path)
        data = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    if response.status_code == 200 or (path == "/plan" and response.status_code == 503):
        return data
    return {}


def _server_root(url: str) -> str:
    base = url.rstrip("/")
    return base[:-3].rstrip("/") if base.endswith("/v1") else base


def _model_resident(client: httpx.Client, config: dict) -> bool:
    """True only when this engine's own model is confirmed loaded on the shared GPU.

    ComfyUI also runs remote API nodes (e.g. Grok video) that never take local
    VRAM, so a non-empty ComfyUI queue alone does not mean the GPU is gone.
    Unknown or unreachable status returns False and keeps the old wait.
    """
    engine = config.get("engine", "ninfer")
    if engine == "ninfer":
        base = config.get("controller_url")
        return isinstance(base, str) and bool(base) and _get(client, base, "/status").get("loaded") is True
    servers = config.get("gpu_servers")
    if not isinstance(servers, dict):
        return False
    for url, name in servers.items():
        if not isinstance(url, str) or not isinstance(name, str) or name.strip() != engine:
            continue
        root = _server_root(url)
        if engine == "glimmer":
            # The standalone llama-server only answers /health with ok while loaded.
            if _get(client, root, "/health").get("status") == "ok":
                return True
        elif engine == "lmstudio":
            rows = _get(client, root, "/api/v0/models").get("data")
            ids = config.get("identifiers", ())
            for row in rows if isinstance(rows, list) else ():
                if isinstance(row, dict) and row.get("state") == "loaded" and (not ids or row.get("id") in ids):
                    return True
    return False


def _comfy_allocated(client: httpx.Client, base: str) -> bool:
    """Active Comfy torch bytes, not allocator cache or other GPU processes."""
    devices = _get(client, base, '/system_stats').get('devices')
    for device in devices if isinstance(devices, list) else ():
        if not isinstance(device, dict) or device.get('type') != 'cuda':
            continue
        total, free = device.get('torch_vram_total'), device.get('torch_vram_free')
        # Ignore the small persistent CUDA workspace after Comfy unloads.
        if type(total) is int and type(free) is int and 0 <= free <= total:
            if total - free >= 256 * 1024**2:
                return True
    return False


def _busy_reason(client: httpx.Client, config: dict) -> str:
    # Only /prompt's count is needed. /queue would expose the entire workflow.
    urls = config.get("comfy_urls")
    for base in urls if isinstance(urls, list) else ():
        if isinstance(base, str) and base:
            info = _get(client, base, "/prompt").get("exec_info")
            remaining = info.get("queue_remaining") if isinstance(info, dict) else None
            if _comfy_allocated(client, base):
                return "ComfyUI is holding GPU memory"
            if type(remaining) is int and remaining > 0:
                # Remote API jobs leave the local model resident; only wait if it is gone.
                if not _model_resident(client, config):
                    return "ComfyUI is rendering or has queued jobs"
                continue

    engine = config.get("engine", "ninfer")
    if _restore_pending(config, engine) and not _model_resident(client, config):
        return f"ComfyUI has not finished restoring {engine}"
    if engine != "ninfer":
        return ""

    base = config.get("controller_url")
    if not isinstance(base, str) or not base:
        return ""
    status = _get(client, base, "/status")
    # /plan prices a *new* load. Checking it while resident counts the model twice.
    if status.get("loaded") is True:
        return ""
    if status.get("state") == "loading":
        return "nInfer is loading"
    if status.get("loaded") is not False or status.get("auto_load_on_request") is not True:
        return ""
    if status.get("load_locked") is True:
        return "nInfer GPU reservation is locked"
    cooldown = status.get("load_retry_in_seconds")
    if isinstance(cooldown, (int, float)) and cooldown > 0:
        return "nInfer is cooling down"
    plan = _get(client, base, "/plan")
    if "error" in plan and _gpu_pressure(str(plan["error"])):
        return "nInfer needs more free GPU memory or compute"
    return ""


def wait_for_gpu(
    agent: Any, *, _retry: Any, messages: Any, conversation_history: Any,
    api_call_count: int, api_error: Exception | None,
) -> GPUWait:
    """Park before sending or on a confirmed load race. Unknown status fails open."""
    config = _settings(agent)
    if not config:
        return GPUWait()
    if api_error is not None and (
        not gpu_refusal(agent, api_error) or getattr(agent, "_current_streamed_assistant_text", "")
    ):
        return GPUWait()

    with httpx.Client(timeout=1.5, trust_env=False) as client:
        reason = _busy_reason(client, config)
        if not reason and not agent._interrupt_requested:
            return GPUWait()
        hint = stop_hint(agent)
        if reason:
            notice = f"⏳ {reason}. Waiting for the GPU" + (f" — {hint}" if hint else "")
            agent._emit_diagnostic_status(notice)
            agent._emit_diagnostic_wait(notice)
        # Comfy can clear the journal before the server accepts requests. Only
        # extend a confirmed handoff, never an unrelated provider outage.
        servers = config.get("gpu_servers")
        restoring = (config.get("engine") == "glimmer" and isinstance(servers, dict)
                     and "glimmer" in servers.values())
        grace_polls = 24  # two minutes at the five-second polling interval
        while reason or agent._interrupt_requested:
            agent._touch_activity(f"Waiting for GPU: {reason}")
            result = turn_interrupt_exit.interruptible_backoff_sleep(
                agent, 5.0, _retry, messages=messages, conversation_history=conversation_history,
                api_call_count=api_call_count, abort_message="Stopped waiting for the GPU.",
                interrupt_text="Operation interrupted while waiting for the GPU.",
                activity_label="Waiting for GPU",
            )
            if result is not None:
                return GPUWait("return", result)
            if _retry.restart_with_redirected_messages:
                return GPUWait("break")
            previous = reason
            reason = _busy_reason(client, config)
            if reason:
                grace_polls = 24
            elif restoring and grace_polls and not _model_resident(client, config):
                grace_polls -= 1
                reason = "ComfyUI released VRAM; waiting for Glimmer to be ready"
            if reason and reason != previous:
                agent._emit_diagnostic_wait(f"⏳ {reason}. Waiting for the GPU")
    name = agent.model if "engine" in config else "nInfer"
    agent._emit_diagnostic_status(f"Resuming the {name} request.")
    return GPUWait("continue")
