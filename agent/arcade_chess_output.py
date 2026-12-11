"""Present confirmed actions from local Agent Chess turns through the held-output path."""
import json
import os
from pathlib import Path
import re
import subprocess


def _bindings():
    return Path("/run/user") / str(os.getuid()) / "arcade-chess-players"


class ChessChoice:
    """Commit the agent's structured response against this seat and event only."""

    def __init__(self, binding, ref, session_id):
        self.binding = binding
        self.ref = ref
        self.session_id = session_id

    retried = False

    def parse(self, text):
        if not isinstance(text, str):
            return None
        try:
            choice = json.loads(text)
        except ValueError:
            return None
        if isinstance(choice, dict) and set(choice) == {self.field} and self.valid(choice[self.field]):
            return choice[self.field]
        return None

    def receipt(self):
        saved = json.loads(self.binding.with_suffix("." + self.kind + "-receipt").read_text())
        if saved["ref"] == self.ref and isinstance(saved["text"], str) and saved["text"].strip():
            return saved["text"]

    def __call__(self, final=None):
        try:
            if saved := self.receipt():
                return saved
        except (OSError, ValueError, KeyError):
            pass
        try:
            value = self.parse(final)
            if value is None:
                return self.failure
            # Keep leading hyphens in spoken text literal when passing the CLI argument.
            args = [str(Path.home()/".local/bin/arcade-chess"), self.kind, self.ref]
            if value.startswith("-"):
                args.append("--")
            result = subprocess.run([*args, value],
                                    env={**os.environ, "HERMES_SESSION_ID": self.session_id},
                                    capture_output=True, timeout=45)
            if result.returncode == 0:
                if saved := self.receipt():
                    return saved
            if self.kind == "say" and json.loads(self.binding.with_suffix(".say").read_text())["ref"] != self.ref:
                return "A newer microphone message arrived before this reply."
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            pass
        return self.failure


class UnavailableChoice(ChessChoice):
    """A closed or superseded seat has no valid action, including model tool calls."""
    retried = True

    def __init__(self, failure):
        self.failure = failure

    def parse(self, text):
        return None

    def __call__(self, final=None):
        return self.failure


class MoveChoice(ChessChoice):
    kind, field, failure = "move", "uci", "Move not submitted."

    def __init__(self, binding, ref, session_id, legal_moves, legal_san=None):
        super().__init__(binding, ref, session_id)
        self.legal_moves = set(legal_moves)
        self.legal_san = legal_san if isinstance(legal_san, dict) else {}

    def parse(self, text):
        if not isinstance(text, str):
            return None
        token = text.strip()
        if token.startswith("{"):
            try:
                obj = json.loads(token)
            except ValueError:
                return None
            if not isinstance(obj, dict) or set(obj) != {"uci"} or not isinstance(obj["uci"], str):
                return None
            token = obj["uci"]
        if token in self.legal_moves:
            return token
        # Only the board can name a SAN for this exact revision. A missing check
        # suffix is harmless when the resulting move still has a single meaning.
        candidates = (token,) if token.endswith(("+", "#")) else (token, token + "+", token + "#")
        matches = {uci for san in candidates if isinstance(uci := self.legal_san.get(san), str)
                   and uci in self.legal_moves}
        return matches.pop() if len(matches) == 1 else None


class SpeechChoice(ChessChoice):
    kind, field, failure = "say", "speech", "Voice reply not sent."

    def valid(self, value):
        return isinstance(value, str) and 1 <= len(value.strip()) <= 1600 and "\0" not in value


def action_receipt(user_message, display_text, session_id):
    if not isinstance(user_message, str) or not isinstance(display_text, str):
        return None
    prefix = display_text + "\n[arcade-chess "
    if not user_message.startswith(prefix) or not hasattr(os, "getuid"):
        return None
    marker = re.match(r"([a-f0-9]{32}) (move|say|status) ([a-f0-9]{12}|-)\]\n", user_message[len(prefix):])
    if not marker:
        return None
    key, action, ref = marker.groups()
    binding = _bindings() / key
    try:
        if json.loads(binding.read_text())["sid"] != session_id:
            return None
    except (OSError, ValueError, KeyError):
        # The seat may have closed between admission and execution. Never show a draft from it.
        return UnavailableChoice("Chess seat closed.")

    context = user_message[len(prefix)+marker.end():]
    if action == "say" and context.startswith("CHESS_SPEAK_V1\n"):
        return SpeechChoice(binding, ref, session_id)
    if action == "move" and context.startswith("CHESS_PICK_V1\n"):
        try:
            row = json.loads(binding.with_suffix(".move").read_text())
            moves = row["legal_moves"]
            if row["ref"] == ref and isinstance(moves, list) and moves and all(
                    isinstance(m, str) and re.fullmatch(r"[a-h][1-8][a-h][1-8][qrbn]?", m) for m in moves):
                return MoveChoice(binding, ref, session_id, moves, row.get("legal_san"))
        except (OSError, ValueError, KeyError):
            pass
        return UnavailableChoice("Chess position changed.")

    def confirmed(final=None):
        if action == "status":
            return display_text
        try:
            row = json.loads(binding.with_suffix("." + action + "-receipt").read_text())
            if row["ref"] == ref and isinstance(row["text"], str) and row["text"].strip():
                return row["text"]
        except (OSError, ValueError, KeyError):
            pass
        return "Move not submitted." if action == "move" else "Voice reply not sent."

    return confirmed
