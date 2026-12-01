"""Windows driver selected at launch must use a named pipe when hosted by WSL."""
import io
from unittest.mock import Mock

import pytest


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('command,windows_pipe', [
    ('/mnt/c/Users/test/Cua/cua-driver.exe', True),
    ('/usr/local/bin/cua-driver', False),
])
def test_late_resolved_driver_uses_matching_socket(monkeypatch, command, windows_pipe):
    from tools.computer_use import cua_backend_daemon as mod
    daemon = mod._EmbeddedCuaDaemon('', 'unrestricted')
    monkeypatch.setattr(mod._driver, 'resolve_cua_driver_cmd', lambda: command)
    monkeypatch.setattr(mod._driver, '_resolve_mcp_invocation', lambda _: (command, ['mcp']))
    monkeypatch.setattr(mod._driver, '_mcp_args_with_overlay_flag', lambda args, **kw: args)
    monkeypatch.setattr(daemon, '_sanitized_env', dict)
    monkeypatch.setattr(daemon, '_socket_ready', lambda env: True)
    process = Mock(stderr=io.StringIO(''))
    process.poll.return_value = None
    spawn = Mock(return_value=process)
    monkeypatch.setattr(mod, 'spawn_owned', spawn)
    daemon.start()
    argv = spawn.call_args.args[0]
    socket = argv[argv.index('--socket') + 1]
    assert socket.startswith('\\\\.\\pipe\\hermes-cua-') is windows_pipe
    assert socket.endswith('.sock') is not windows_pipe
    assert '--permission-mode' in argv and 'unrestricted' in argv
    _, proxy_args = daemon.proxy_invocation()
    assert proxy_args[proxy_args.index('--socket') + 1] == socket
