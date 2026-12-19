"""Inline images in the classic CLI scrollback: the user's attachments and image tool results.

The scrollback measures text rows. Image escapes travel separately, so cropping the
transcript cannot turn a partial escape into text. Kitty can reuse its placeholders.
Sixel rows carry a reference to a local file revision so a resize can repaint just the
space still visible. iTerm2 overlays remain a one-time paint.

The kitty id color rides in prompt_toolkit's zero-width ``\\001…\\002`` brackets: its ANSI
printer would otherwise quantize the truecolor that carries the image id to the output's color
depth (256 by default). Half-block colors go through that quantization on purpose, like the rest
of the scrollback.
"""

from __future__ import annotations

import os
import random
import shutil
import sys
from collections.abc import Iterable
from functools import partial
from itertools import groupby
from pathlib import Path

from agent.terminal_image import (
    InlineImage,
    half_block,
    local_image_path,
    probe_vscode_images,
    render_inline_image,
    resolve_inline_mode,
)

_INDENT = "  "
# The text and placeholder budgets match ui-tui/src/config/limits.ts.
_MAX_COLS = 64
_MAX_ROWS = 16
# Use the visible area for sixel previews, leaving room for the prompt and tool line.
_SIXEL_COLS = 192
_SIXEL_ROWS = 54
_PROMPT_ROWS = 10
# Odds per launch of the "VS Code can show full images" hint: occasional, never every start.
_VSCODE_HINT_ODDS = 0.2


def _zero_width(seq: str) -> str:
    return f"\001{seq}\002"


def _passthrough(seq: str) -> str:
    from hermes_cli.cli_terminal_mixin import _tmux_passthrough
    return _tmux_passthrough(seq) if os.environ.get("TMUX") else seq


def image_rows(image: InlineImage) -> list[tuple[str, str]]:
    """*image* as ``(row, raw)`` pairs: ``row`` is history-safe scrollback text, ``raw`` the
    escape written verbatim right after it (the transmit: first kitty row, last iTerm2 or sixel row)."""
    if image.mode == "kitty":
        r, g, b = bytes.fromhex(image.color[1:])
        color, reset = _zero_width(f"\x1b[38;2;{r};{g};{b}m"), _zero_width("\x1b[39m")
        rows = [(_INDENT + color + row + reset, "") for row in image.placeholder]
        rows[0] = (rows[0][0], _passthrough(image.transmit))
        return rows
    if image.mode in ("iterm", "sixel"):
        # Reserve the rows as empty lines (text written over an image cell erases it), then from
        # the start of the last one jump to the first, past the indent, draw, and restore.
        # tmux must see sixel itself to track the cursor, scale per client and repaint on scroll.
        # A passthrough DCS bypasses that tracking and can paint at an unrelated screen position.
        transmit = _passthrough(image.transmit) if image.mode == "iterm" else image.transmit
        draw = ""
        for offset, seq in ((0, transmit), *image.extra_strips):
            distance = image.rows - 1 - offset
            up = f"\x1b[{distance}A" if distance else ""
            draw += f"\x1b7{up}\x1b[{len(_INDENT)}C{seq}\x1b8"
        return [("", "")] * (image.rows - 1) + [("", draw)]
    return [(_INDENT + "".join(half_block(t, b) for t, b in row) + "\x1b[0m", "") for row in image.cells]


def _revision(path: Path) -> tuple[int, ...] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _redraw_sixel(path: Path, revision: tuple[int, ...], columns: int, rows: int) -> str:
    """Repaint only the original file, within the reserved rows remaining after a crop."""
    if _revision(path) != revision or resolve_inline_mode("sixel", overlays=True) != "sixel":
        return ""
    image = render_inline_image(path, mode="sixel", max_cols=min(_SIXEL_COLS, columns - len(_INDENT) - 1),
                                max_rows=rows)
    return image_rows(image)[-1][1] if image else ""


def replay_payload(lines: list[str], columns: int, *, newline: bool):
    """Build a single paint. Only complete, newly encoded escapes reach the terminal."""
    from cli import _PT_ANSI as ANSI
    from prompt_toolkit.formatted_text import FormattedText, to_formatted_text

    def callback(line):
        return getattr(line, "redraw", None)

    if not any(map(callback, lines)):
        return ANSI("\n".join(lines) + ("\n" if newline else ""))
    fragments = FormattedText()
    for index, (redraw, group) in enumerate(groupby(lines, callback)):
        rows = list(group)
        if index:
            fragments.append(("", "\n"))
        fragments.extend(to_formatted_text(ANSI("\n".join(rows))))
        if redraw:
            fragments.append(("[ZeroWidthEscape]", redraw(columns, len(rows))))
    if newline:
        fragments.append(("", "\n"))
    return fragments


def vscode_images_hint(configured) -> bool:
    """Probe VS Code's image support before prompt_toolkit owns the tty; True when the
    occasional "turn on VS Code images" hint should print this launch.

    Only ``auto`` probes and hints: a pinned mode is the user's own choice.
    """
    if str(configured).strip().lower() != "auto" and configured not in (None, True):
        return False
    return probe_vscode_images() is False and random.random() < _VSCODE_HINT_ODDS


def print_inline_images(cli, paths: Iterable) -> None:
    """Print each image in *paths* under the current scrollback line, per ``display.inline_images``."""
    from cli import _cprint, _terminal_columns
    stdout = sys.__stdout__
    if stdout is None or not stdout.isatty():
        return
    mode = resolve_inline_mode(getattr(cli, "_inline_images_mode", "auto"), overlays=True)
    if mode == "off":
        return
    available = _terminal_columns() - len(_INDENT) - 1
    max_cols, max_rows = min(_MAX_COLS, available), _MAX_ROWS
    if mode == "sixel":
        max_cols = min(_SIXEL_COLS, available)
        max_rows = min(_SIXEL_ROWS, max(1, shutil.get_terminal_size().lines - _PROMPT_ROWS))
    for path in filter(None, map(local_image_path, map(str, paths))):  # the same files the TUI draws
        redraw = None
        if mode == "sixel" and (revision := _revision(Path(path))):
            redraw = partial(_redraw_sixel, Path(path).absolute(), revision)
        image = render_inline_image(path, mode=mode, max_cols=max_cols, max_rows=max_rows)
        # One print per row, like the diff printer: a whole truecolor image in a single write
        # overruns the Windows console write and the tail rows are lost.
        for row, raw in image_rows(image) if image is not None else ():
            _cprint(row, raw=raw, redraw=redraw)
