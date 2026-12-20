"""Opt-in, read-only admission checks for model servers sharing a GPU with ComfyUI."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from agent import turn_recovery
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
    if model == "ninfer":
        return config
    models = config.get("comfy_models")
    engine = models.get(model) if isinstance(models, dict) and isinstance(model, str) else None
    if not isinstance(engine, str) or not engine.strip():
        return {}
    # A standalone server has its own lifetime. nInfer's lock and load plan
    # describe a different process and can stay blocked while this model is ready.
    return {"comfy_urls": config.get("comfy_urls"), "engine": engine,
            "restore_journal": config.get("restore_journal")}


def _restore_pending(path: object, engine: str) -> bool:
    if not isinstance(path, str) or not path:
        return False
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(entries, list) and any(
        isinstance(row, dict) and row.get("engine") == engine for row in entries
    )


def _gpu_pressure(text: str) -> bool:
    return any(marker in text.lower() for marker in (
        "gpu_busy", "gpu_pressure", "gpu compute busy:", "no safe context fits",
        "insufficient gpu memory during startup", "load_cooldown", "gpu recovery: retry in",
    ))


def gpu_refusal(agent: Any, error: Exception) -> bool:
    status = getattr(error, "status_code", None)
    if status not in (500, 502, 503, 504) or not (config := _settings(agent)):
        return False
    # CLIProxy can wrap a JSON upstream error in an auth_unavailable message.
    text = f"{error} {getattr(error, 'body', '')}".lower()
    if status == 503 and _gpu_pressure(text):
        return True
    # A shared server can exit between admission and the proxy connecting.
    # Only bypass the streaming replay when contention is actually confirmed.
    if "engine" not in config or not any(marker in text for marker in (
        "connection refused", "connection reset by peer", "i/o timeout", "model is loading",
    )):
        return False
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


def _busy_reason(client: httpx.Client, config: dict) -> str:
    # Only /prompt's count is needed. /queue would expose the entire workflow.
    urls = config.get("comfy_urls")
    for base in urls if isinstance(urls, list) else ():
        if isinstance(base, str) and base:
            info = _get(client, base, "/prompt").get("exec_info")
            remaining = info.get("queue_remaining") if isinstance(info, dict) else None
            if type(remaining) is int and remaining > 0:
                return "ComfyUI is rendering or has queued jobs"

    if engine := config.get("engine"):
        if _restore_pending(config.get("restore_journal"), engine):
            return f"ComfyUI has not finished restoring {engine}"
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
        while reason or agent._interrupt_requested:
            agent._touch_activity(f"Waiting for GPU: {reason}")
            result = turn_recovery.interruptible_backoff_sleep(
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
            if reason and reason != previous:
                agent._emit_diagnostic_wait(f"⏳ {reason}. Waiting for the GPU")
    name = agent.model if "engine" in config else "nInfer"
    agent._emit_diagnostic_status(f"Resuming the {name} request.")
    return GPUWait("continue")
