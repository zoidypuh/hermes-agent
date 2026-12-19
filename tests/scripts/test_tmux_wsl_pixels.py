"""Exercise the optional WSL tmux hook on a private, real Linux PTY."""
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.platforms("linux")
@pytest.mark.parametrize(("wt", "before", "after"), [
    (True, (0, 0), (1240, 1280)),
    (True, (992, 1024), (992, 1024)),
    (False, (0, 0), (0, 0)),
])
def test_only_supply_missing_windows_terminal_pixels(wt, before, after):
    import fcntl
    import termios

    hook = Path(__file__).resolve().parents[2] / "scripts" / "tmux_wsl_pixels.py"
    master, slave = os.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 64, 124, *before))
        env = os.environ.copy()
        env.pop("WT_SESSION", None)
        if wt:
            env["WT_SESSION"] = "test"
        # Execute the helper against the child itself, with the slave as its stdin.
        subprocess.run(
            [sys.executable, "-I", "-c",
             "import os,runpy,sys; runpy.run_path(sys.argv[1])['supply_pixels'](str(os.getpid()))", str(hook)],
            stdin=slave, env=env, check=True, timeout=5,
        )
        size = fcntl.ioctl(master, termios.TIOCGWINSZ, bytes(8))
        assert struct.unpack("HHHH", size) == (64, 124, *after)
    finally:
        os.close(slave)
        os.close(master)
