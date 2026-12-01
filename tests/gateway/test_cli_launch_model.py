"""An explicit CLI model survives a named custom provider's different default."""

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon


@pytest.mark.parametrize("named_profile,explicit_provider", [(False, False), (True, False), (True, True)])
def test_cli_model_overrides_custom_provider_default(tmp_path, named_profile, explicit_provider):
    root = Path(__file__).resolve().parents[2]
    user = tmp_path / "user"
    user.mkdir()
    home = tmp_path / "state"
    home.mkdir()
    peer = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    peer.requests = []
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    config = {
        "model": {"provider": "fixture-proxy", "default": "configured-default"},
        "providers": {"fixture-proxy": {
            "base_url": f"http://127.0.0.1:{peer.server_port}/v1",
            "api_key": "fixture-key",
            "default_model": "configured-default",
            "models": ["configured-default", "requested-model"],
        }},
        "auxiliary": {"title_generation": {"enabled": False}},
        "platform_toolsets": {"cli": []},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "gateway": {"multiplex_profiles": named_profile},
    }
    (home / "config.yaml").write_text(json.dumps(config))
    profile = home / "profiles" / "secondary" if named_profile else home
    if named_profile:
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text(json.dumps(config))
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root))
    args = {"query": "MODEL_OVERRIDE_PROBE", "quiet": True, "model": "requested-model", "reasoning": "low"}
    if explicit_provider:
        args["provider"] = "fixture-proxy"
    try:
        with daemon(root, home, env, barrier=False):
            if named_profile:
                primary = subprocess.run(
                    [sys.executable, "-c", "import cli; cli.main(query='PRIMARY_PROBE', quiet=True)"],
                    cwd=user, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, timeout=70, check=False,
                )
                assert primary.returncode == 0, primary.stdout + primary.stderr
                peer.requests.clear()
            result = subprocess.run(
                [sys.executable, "-c", "import cli; cli.main(**" + repr(args) + ")"],
                cwd=user, env={**env, "HERMES_HOME": str(profile)}, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=70, check=False,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert peer.requests
            assert {body["model"] for body in peer.requests} == {"requested-model"}
    finally:
        peer.shutdown()
        peer.server_close()
        thread.join(timeout=5)
