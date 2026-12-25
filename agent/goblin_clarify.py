"""Request-scoped Goblin clarification callback; ordinary CLI prompts stay local."""
import json
import re
import time
import uuid
from urllib.request import Request, urlopen
from urllib.parse import urlencode

from speech.synthesis.xai_tags import normalize_xai_tags


def bind_request(agent, message, *, turn_id=None):
    vars(agent).pop("_goblin_request", None)
    if getattr(agent, "platform", "") == "subagent" or getattr(agent, "_parent_session_id", None):
        return
    if not isinstance(message, str):
        return
    compact = re.match(r"\A\[goblin mode='(text|voice)' uid=([0-9a-f-]{36})(?: tts=(xai|openai|fish) speech_tags=(supported|omit))?\](?:\s|$)", message)
    if compact:
        try:
            uid = str(uuid.UUID(compact[2]))
        except ValueError:
            return
        agent._goblin_request = {
            "uid": uid, "mode": compact[1], "agent_id": "", "url": "", "turn_id": turn_id,
            "xai_speech": compact[3] == "xai" and compact[4] == "supported",
        }
        if compact[1] == "voice" and agent._goblin_request["xai_speech"]:
            agent._goblin_request["voice_stream"] = VoiceEnvelopeStream(uid)
        return
    match = re.match(r"\A\[Goblin request ([^\]\r\n]+)\](?:\s|$)", message)
    if not match:
        return
    fields = {}
    for part in match[1].split():
        key, sep, value = part.partition("=")
        if not sep or key in fields:
            return
        fields[key] = value
    try:
        uid = str(uuid.UUID(fields.get("uid", "")))
    except ValueError:
        return
    if fields.get("agent") not in {"kira", "mara", "vera", "lara"}:
        return
    url = fields.get("clarify", "")
    if url and not re.fullmatch(r"https?://[A-Za-z0-9.:-]+", url):
        return
    agent._goblin_request = {"uid": uid, "agent_id": fields["agent"], "url": url, "turn_id": turn_id}


class VoiceEnvelopeStream:
    """Keep [V] transport literal and emit complete phrases to the terminal and speech observer."""

    def __init__(self, uid):
        self.marker = f"[V uid={uid}]"
        self.tail = ""
        self.inside = False
        self.pending = []

    def feed(self, text):
        prefix = ""
        if not self.inside:
            # The marker itself may have crossed several provider deltas.
            seen = self.tail + text
            self.tail = seen[-len(self.marker):]
            _, found, body = seen.partition(self.marker)
            if not found:
                return text
            self.inside = True
            self.tail = ""
            prefix, text = text[:len(text) - len(body)], body
        # While waiting for a closer, avoid rescanning spoken words on every token.
        if self.pending and "]" not in text and ">" not in text:
            self.pending.append(text)
            return prefix
        if self.pending:
            text = "".join(self.pending) + text
            self.pending.clear()
        body, end, rest = text.partition("[/V]")
        spoken = normalize_xai_tags(body, partial=not end)
        if end:
            self.inside = False
        elif body and not spoken:
            self.pending.append(body)
        return prefix + spoken + end + rest


def normalize_spoken_reply(agent, text):
    """Repair only the current xAI answer, keeping the transport and any appendix intact."""
    route = vars(agent).get("_goblin_request")
    if not route or not route.get("xai_speech") or not isinstance(text, str):
        return text
    if route["mode"] == "text":
        return normalize_xai_tags(text)
    # A fenced voice envelope is transport, not a Markdown code example.
    before, opening, rest = text.partition(f"[V uid={route['uid']}]")
    body, closing, after = rest.partition("[/V]")
    if not opening or not closing:
        return text
    return before + opening + normalize_xai_tags(body) + closing + after


def clear_request(agent, turn_id):
    route = getattr(agent, "_goblin_request", None)
    if route is not None and route["turn_id"] == turn_id:
        vars(agent).pop("_goblin_request", None)


def callback_for(agent):
    route = getattr(agent, "_goblin_request", None)
    if route is None:
        return getattr(agent, "clarify_callback", None)
    return lambda questions: ask(agent, route, questions)


def _post(url, payload):
    request = Request(url + "/api/realtime/clarify", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(request, timeout=5) as response:
        result = json.load(response)
    if result.get("ok") is not True:
        raise ValueError("Goblin rejected clarification")
    return result


def resolve_route(route):
    """Find the active UID at configured origins; prompt contents cannot pick a URL."""
    from hermes_cli.config import load_config_readonly

    config = load_config_readonly().get("goblin_relay", {})
    origins = config.get("origins", []) if isinstance(config, dict) else []
    if not isinstance(origins, list):
        return
    for origin in origins:
        if not isinstance(origin, str) or not re.fullmatch(r"https?://[A-Za-z0-9.:-]+", origin):
            continue
        try:
            request = Request(origin + "/api/realtime/request-route?" + urlencode({"uid": route["uid"]}))
            with urlopen(request, timeout=2) as response:
                result = json.load(response)
            if result.get("uid") == route["uid"] and result.get("agent_id") in {"vera", "mara", "lara"}:
                route.update(url=origin, agent_id=result["agent_id"])
                return
        except (OSError, ValueError):
            continue


def prepare_request_skill(agent, message, persisted, history):
    if getattr(agent, "_goblin_request", None) is None:
        return message, persisted
    raw = persisted if persisted is not None else message
    return load_request_skill(agent, message, history), raw


def load_request_skill(agent, message, history):
    """Append current skill instructions to the API input only when absent from context."""
    if getattr(agent, "_goblin_request", None) is None:
        return message
    from agent.skill_commands import build_preloaded_skills_prompt

    prompt, loaded, missing = build_preloaded_skills_prompt(["switchboard-voice"])
    if missing or not loaded:
        raise RuntimeError("Goblin requires the installed switchboard-voice skill")
    for row in history or []:
        content = row.get("api_content", row.get("content", ""))
        if isinstance(content, str) and prompt in content:
            return message
    if not isinstance(message, str):
        return message
    return message + "\n\n" + prompt


def ask(agent, route, questions):
    from approval.clarify_gateway import get_clarify_timeout

    notice = ("No user answer was received through Goblin Relay. Do not treat a recommended "
              "choice as accepted. Stop the dependent work and report the unanswered question.")
    if not route["url"] and "mode" in route:
        resolve_route(route)
    if not route["url"]:
        return {"answers": {}, "outcome": "undelivered", "notice": notice}
    timeout = get_clarify_timeout()
    deadline = time.monotonic() + timeout if timeout > 0 else None
    payload = {"uid": route["uid"], "agent_id": route["agent_id"], "id": str(uuid.uuid4())}
    outcome = "undelivered"
    try:
        result = _post(route["url"], {**payload, "action": "open", "questions": questions})
        while result["outcome"] == "pending":
            if getattr(agent, "_interrupt_requested", False) or getattr(agent, "_goblin_request", None) is not route:
                outcome = "cancelled"
                break
            if deadline is not None and time.monotonic() >= deadline:
                outcome = "timed_out"
                break
            time.sleep(.5)
            result = _post(route["url"], {**payload, "action": "poll"})
        else:
            return {"answers": result["answers"], "outcome": result["outcome"],
                    **({} if result["outcome"] == "submitted" else {"notice": notice})}
    except (OSError, ValueError, KeyError):
        # A failed POST may already have created the card. Close by its exact ID;
        # never fall back to an invisible CLI picker or replay the task.
        outcome = "undelivered"
    try:
        result = _post(route["url"], {**payload, "action": "close", "outcome": outcome})
        if result["outcome"] == "submitted":
            return {"answers": result["answers"], "outcome": "submitted"}
    except (OSError, ValueError, KeyError):
        pass  # Relay expires abandoned cards after the last poll lease.
    return {"answers": {}, "outcome": outcome, "notice": notice}
