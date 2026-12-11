"""A ``hold_stream`` plugin holds the agent's user-facing text until its rewrite lands.

Every surface (messaging, TUI/Desktop/CLI viewers, API server, ACP, managed workers) receives the
reply through the agent's display callbacks, so the agent is the one place the hold must apply: no
text delta and no interim commentary leaves it while a loaded ``transform_llm_output`` plugin in
the session's profile declared ``hold_stream=True``. The final reply is the rewrite. A plugin that
did not declare it keeps the normal stream (control).
"""

import json
import os
from pathlib import Path

import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Raw, Text, ToolCall, _chunk
from tests.fakes.redactor_plugin import COMMENTARY, RAW, REWRITE, raw_leaks, redactor_home, redactor_turn


def _text_after_tool_call():
    """A tool-call response whose text arrives after the call began streaming: the agent routes
    that text through its suppressed-content path rather than the ordinary delta path."""
    call = {"index": 0, "id": "call_late_text", "type": "function",
            "function": {"name": "todo_list", "arguments": "{}"}}
    finish = {**_chunk({}, "tool_calls"), "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}
    frames = [_chunk({"role": "assistant", "content": ""}), _chunk({"tool_calls": [call]}),
              _chunk({"content": COMMENTARY}), finish]
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
    return [Raw(body=body, content_type="text/event-stream"), Text(RAW, chunk_chars=6)]


TURNS = {"commentary_then_tool": redactor_turn, "text_after_tool_call": _text_after_tool_call}


@pytest.mark.parametrize("turn", TURNS)
@pytest.mark.parametrize("hold", [True, False], ids=["hold_stream", "plain_transform"])
def test_held_turns_show_only_the_rewritten_final(hold, turn):
    from hermes_cli import plugins
    from run_agent import AIAgent

    home = Path(os.environ["HERMES_HOME"])
    with FakeLLMServer(TURNS[turn]()) as srv:
        redactor_home(home, srv.base_url, hold=hold)
        plugins._reset_plugin_managers_for_tests()
        try:
            agent = AIAgent(base_url=srv.base_url, api_key="sk-fake-e2e", provider="custom", model="fake-model",
                            quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["todo"])
            shown: list = []
            agent.stream_delta_callback = shown.append
            agent.interim_assistant_callback = lambda text, **_: shown.append(text)
            result = agent.run_conversation("show me the config")
        finally:
            plugins._reset_plugin_managers_for_tests()

    assert result["final_response"] == REWRITE
    assert len(srv.main_requests()) == 2  # the tool round ran, then the answer
    if hold:
        assert [text for text in shown if text] == []
    else:  # the plain transform rewrites the final only; the stream and commentary showed raw text
        assert COMMENTARY in shown and raw_leaks(shown)


def test_a_held_guardrail_halt_reply_is_not_streamed_ahead_of_the_rewrite():
    """A turn the tool-loop guardrail halts ends with Hermes' halt explanation, pushed straight to
    the display callback so SSE/TUI clients see why the agent stopped. Held, it arrives only as the
    final (after ``transform_llm_output``), never as a stream delta first."""
    from hermes_cli import plugins
    from run_agent import AIAgent

    home = Path(os.environ["HERMES_HOME"])
    # Distinct failing paths: the same_tool_failure halt (an identical call only steers, #96247).
    failing = [ToolCall("read_file", {"path": str(home / "missing" / f"SECRET-{i}.txt")}) for i in range(6)]
    with FakeLLMServer(failing + [Text(RAW)]) as srv:
        redactor_home(home, srv.base_url, hold=True)
        with (home / "config.yaml").open("a", encoding="utf-8") as config:
            config.write("tool_loop_guardrails:\n  hard_stop_enabled: true\n  hard_stop_after:\n    same_tool_failure: 2\n")
        plugins._reset_plugin_managers_for_tests()
        try:
            agent = AIAgent(base_url=srv.base_url, api_key="sk-fake-e2e", provider="custom", model="fake-model",
                            quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["file"])
            shown: list = []
            agent.stream_delta_callback = shown.append
            result = agent.run_conversation("read the secret file")
        finally:
            plugins._reset_plugin_managers_for_tests()

    assert result["turn_exit_reason"] == "guardrail_halt" and result["final_response"]
    assert [text for text in shown if text] == []


def test_arcade_chess_persists_and_streams_only_the_acknowledged_move(tmp_path,monkeypatch):
    from agent import arcade_chess_output
    monkeypatch.setattr("pm.environments._payload_manifest", lambda _: None)
    from run_agent import AIAgent
    monkeypatch.setattr(arcade_chess_output, "_bindings", lambda: tmp_path)
    key = "1" * 32
    ref = "a" * 12
    title = "e4 · Your move"
    with FakeLLMServer(redactor_turn()) as srv:
        agent = AIAgent(base_url=srv.base_url,api_key="sk-fake-e2e",provider="custom",model="fake-model",
                        quiet_mode=True,skip_context_files=True,skip_memory=True,enabled_toolsets=["todo"])
        (tmp_path/key).write_text(json.dumps({"sid":agent.session_id}))
        (tmp_path/(key+".move-receipt")).write_text(json.dumps({"ref":ref,"text":"e5"}))
        shown = []
        agent.stream_delta_callback = shown.append
        agent.interim_assistant_callback = lambda text, **_: shown.append(text)
        message = f"{title}\n[arcade-chess {key} move {ref}]\nboard"
        assert arcade_chess_output.action_receipt(message, message, agent.session_id) is None
        result = agent.run_conversation(message,persist_user_message=title)
        assert result["final_response"] == "e5"
        assert not result.get("pre_transform_response")
        assert not any(shown)
        assert RAW not in str(result["final_response"])


@pytest.mark.parametrize("reply", ['{"uci":"c7c5"}', "c5"])
def test_arcade_chess_model_picks_without_tool_call(tmp_path, monkeypatch, reply):
    import subprocess
    from types import SimpleNamespace
    from agent import arcade_chess_output
    from run_agent import AIAgent

    monkeypatch.setattr("pm.environments._payload_manifest", lambda _: None)
    monkeypatch.setattr(arcade_chess_output, "_bindings", lambda: tmp_path)
    key, ref = "1" * 32, "a" * 12
    title = "e4 · Your move"
    calls = []

    def play(args, *, env, **kwargs):
        assert args[1:] == ["move", ref, "c7c5"]
        assert env["HERMES_SESSION_ID"] == agent.session_id
        calls.append(args[3])
        (tmp_path/(key+".move-receipt")).write_text(json.dumps({"ref": ref, "text": "c5"}))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(arcade_chess_output, "subprocess", SimpleNamespace(run=play, TimeoutExpired=subprocess.TimeoutExpired))
    with FakeLLMServer([Text("ready"), ToolCall("todo", {"todos": []}), Text(reply)]) as srv:
        agent = AIAgent(base_url=srv.base_url, api_key="sk-fake-e2e", provider="custom", model="fake-model",
                        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["todo"])
        (tmp_path/key).write_text(json.dumps({"sid": agent.session_id}))
        moves = ["e7e5", "c7c5"]
        (tmp_path/(key+".move")).write_text(json.dumps({"ref": ref, "legal_moves": moves, "legal_san": {"c5": "c7c5"}}))
        message = f"{title}\n[arcade-chess {key} move {ref}]\nCHESS_PICK_V1\nchoose a legal move"
        choice = arcade_chess_output.action_receipt(message, title, agent.session_id)
        for bad in ('{"uci":"a1a8"}', 'Maybe c7c5', '{"uci":"c7c5","other":"e7e5"}'):
            assert choice(bad) == "Move not submitted."
        assert calls == []
        shown = []
        agent.stream_delta_callback = shown.append
        prior = agent.run_conversation("Ready to play?")
        shown.clear()
        result = agent.run_conversation(message, conversation_history=prior["messages"], persist_user_message=title)
        chat, move, retry = srv.main_requests()
        assert chat["tools"] == move["tools"] == retry["tools"]
        assert chat["messages"] == move["messages"][:len(chat["messages"])]
        assert move["messages"][:-1] == retry["messages"][:-1]
        assert "response_format" not in move and "response_format" not in retry
        assert all(m["role"] != "tool" for m in retry["messages"])
        assert result["final_response"] == choice('{"uci":"c7c5"}') == "c5"
        assert calls == ["c7c5"] and not any(shown)


def test_arcade_move_notation_matches_only_the_bound_legal_move(tmp_path, monkeypatch):
    from agent import arcade_chess_output as chess
    import json

    monkeypatch.setattr(chess, "_bindings", lambda: tmp_path)
    key, ref = "7" * 32, "a" * 12
    (tmp_path / key).write_text(json.dumps({"sid": "kira-test"}))
    moves = {"Nc6": "b8c6", "O-O": "e8g8", "a8=Q+": "a7a8q",
             "Nbc3": "b1c3", "Ndc3": "d1c3", "Qa4": "not-legal"}
    allowed = list(moves.values())[:-1]
    (tmp_path / (key + ".move")).write_text(json.dumps({
        "ref": ref, "legal_moves": allowed, "legal_san": moves,
    }))
    message = f"Your move\n[arcade-chess {key} move {ref}]\nCHESS_PICK_V1\nChoose a move."
    choice = chess.action_receipt(message, "Your move", "kira-test")
    for text, uci in [(' Nc6 ', 'b8c6'), ('b8c6', 'b8c6'), ('{"uci":"Nc6"}', 'b8c6'),
                      ('O-O', 'e8g8'), ('a8=Q', 'a7a8q'), ('Nbc3', 'b1c3')]:
        assert choice.parse(text) == uci
    for text in ('Nc3', 'Qa4', 'Nc6+', 'play Nc6', 'Nc6 or O-O', '{"uci":null}', '{"uci":"Nc6","x":1}'):
        assert choice.parse(text) is None


def test_arcade_speech_uses_the_current_ref_and_only_returns_receipted_words(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent import arcade_chess_output as chess
    from run_agent import AIAgent

    monkeypatch.setattr(chess, "_bindings", lambda: tmp_path)
    key, ref, title = "2" * 32, "b" * 12, "Second half"
    line = "I heard both halves."
    sent = []
    def play(args, *, env, **kwargs):
        assert args[1:] == ["say", ref, line] and env["HERMES_SESSION_ID"] == agent.session_id
        sent.append(args[-1])
        (tmp_path/(key+".say-receipt")).write_text(json.dumps({"ref":ref,"text":line}))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(chess, "subprocess", SimpleNamespace(run=play,TimeoutExpired=TimeoutError))
    with FakeLLMServer([Text(json.dumps({"speech":line}))]) as srv:
        agent = AIAgent(base_url=srv.base_url,api_key="sk-fake-e2e",provider="custom",model="fake-model",
                        quiet_mode=True,skip_context_files=True,skip_memory=True,enabled_toolsets=["todo"])
        (tmp_path/key).write_text(json.dumps({"sid":agent.session_id}))
        message = f"{title}\n[arcade-chess {key} say {ref}]\nCHESS_SPEAK_V1\nReturn your spoken words."
        choice=chess.action_receipt(message,title,agent.session_id)
        assert choice('{"speech":""}') == "Voice reply not sent." and sent == []
        result=agent.run_conversation(message,persist_user_message=title)
        assert result["final_response"] == choice(None) == line and sent == [line]
        [request] = srv.main_requests()
        assert request["tools"] and "response_format" not in request


def test_superseded_chess_position_cannot_run_tools(tmp_path, monkeypatch):
    from agent import arcade_chess_output
    from run_agent import AIAgent

    monkeypatch.setattr(arcade_chess_output, "_bindings", lambda: tmp_path)
    key, ref, title = "3" * 32, "c" * 12, "Your move"
    with FakeLLMServer([ToolCall("todo", {"todos": []})]) as srv:
        agent = AIAgent(base_url=srv.base_url, api_key="sk-fake-e2e", provider="custom", model="fake-model",
                        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["todo"])
        (tmp_path / key).write_text(json.dumps({"sid": agent.session_id}))
        message = f"{title}\n[arcade-chess {key} move {ref}]\nCHESS_PICK_V1\nReturn a move."
        result = agent.run_conversation(message, persist_user_message=title)
        assert result["final_response"] == "Chess position changed."
        assert len(srv.main_requests()) == 1
        assert not any(row.get("role") == "tool" for row in result["messages"])
