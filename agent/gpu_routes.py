"""Resolve GPU ownership from local model routes and the active restore journal."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import hermes_yaml as yaml


@dataclass(frozen=True)
class GPURoute:
    engine: str
    identifiers: tuple[str, ...]


def pending_models(path: object) -> tuple[GPURoute, ...]:
    if not isinstance(path, str) or not path:
        return ()
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ()
    if not isinstance(entries, list):
        return ()
    return tuple(
        GPURoute(row["engine"], (row["id"],) if isinstance(row.get("id"), str) else ())
        for row in entries
        if isinstance(row, dict) and isinstance(row.get("engine"), str) and row["engine"]
    )


def _rows(value):
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _names(service: dict, model: dict, force_prefix: bool) -> tuple[str, ...]:
    prefix = _text(service.get("prefix")).strip("/")
    names = tuple(dict.fromkeys(filter(None, (_text(model.get("name")), _text(model.get("alias"))))))
    qualified = tuple(f"{prefix}/{name}" for name in names) if prefix else ()
    return qualified if prefix and force_prefix else names + qualified


@lru_cache(maxsize=8)
def _catalog(path: Path, stamp: tuple[int, int, int], servers: tuple[tuple[str, str], ...]) -> dict[str, GPURoute]:
    # Cache only route names and engine labels, never the proxy configuration.
    doc = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(doc, dict):
        return {}
    targets = dict(servers)
    routes: dict[str, GPURoute] = {}
    for service in _rows(doc.get("openai-compatibility")):
        if service.get("disabled") is True:
            continue
        engine = targets.get(_text(service.get("base-url")).rstrip("/"), "")
        for model in _rows(service.get("models")):
            names = _names(service, model, doc.get("force-model-prefix") is True)
            ids = tuple(dict.fromkeys(filter(None, (_text(model.get("name")), _text(model.get("alias")), *names))))
            route = GPURoute(engine, ids)
            for name in names:
                # A shared alias might also route to another host. Never park it
                # solely because it has the same prefix or name as a GPU model.
                if name in routes and routes[name] != route:
                    routes[name] = GPURoute("", ())
                else:
                    routes[name] = route
    return routes


def _lookup(config: dict, model: str, servers: dict[str, str]) -> GPURoute | None:
    filename = _text(config.get("proxy_catalog"))
    if filename:
        path = Path(filename)
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
            route = _catalog(path, stamp, tuple(sorted(servers.items()))).get(model)
        except (OSError, ValueError, yaml.YAMLError):
            route = None
        if route is not None:
            return route if route.engine else None
    # A dynamically loaded instance may not be in the proxy catalog yet.
    for pending in pending_models(config.get("restore_journal")):
        if model in pending.identifiers:
            return pending
    return None


def resolve_route(config: dict, base_url: object, model: str) -> GPURoute | None:
    base = _text(base_url).rstrip("/")
    configured = config.get("gpu_servers")
    if not base or not model or not isinstance(configured, dict):
        return None
    servers = {_text(url).rstrip("/"): _text(engine) for url, engine in configured.items()
               if _text(url) and _text(engine)}
    if base in servers:
        return GPURoute(servers[base], (model,))
    proxies = config.get("proxy_urls")
    if isinstance(proxies, list):
        for url in proxies:
            root = _text(url).rstrip("/")
            if root and (base == root or base.startswith(root + "/")):
                return _lookup(config, model, servers)
    return None
