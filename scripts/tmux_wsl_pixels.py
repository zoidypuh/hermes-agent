"""tmux 3.4 client hook for Windows Terminal on WSL. See the CLI inline image guide."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def supply_pixels(pid: str) -> None:
    # tmux may also have SSH or control clients. Check the attaching client, not
    # the server environment, which belongs to whichever terminal started it.
    import fcntl
    import struct
    import termios

    if not pid.isdecimal():
        return
    client = Path("/proc") / pid
    if not any(v.startswith(b"WT_SESSION=") for v in (client / "environ").read_bytes().split(b"\0")):
        return
    stdin = client / "fd/0"
    if stdin.readlink().parent != Path("/dev/pts"):
        return
    fd = os.open(stdin, os.O_RDONLY | os.O_NOCTTY)
    try:
        size = fcntl.ioctl(fd, termios.TIOCGWINSZ, bytes(8))
        rows, cols, x, y = struct.unpack("HHHH", size)
        # Windows Terminal reports CSI 6;20;10t for its virtual sixel cell,
        # independent of the font and monitor DPI. Leave real geometry alone.
        if x or y or not (0 < rows <= 65535 // 20 and 0 < cols <= 65535 // 10):
            return
        if fcntl.ioctl(fd, termios.TIOCGWINSZ, bytes(8)) == size:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, cols * 10, rows * 20))
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        supply_pixels(sys.argv[1])
    except (FileNotFoundError, ProcessLookupError):
        pass  # The client detached while the hook was queued.
