"""Compact Goblin input loads the installed skill without repeating it over tmux."""
import logging
from types import SimpleNamespace

import pytest

from agent import goblin_clarify as goblin

UID = "807c6dde-253f-4754-92f5-419b89319a6c"


@pytest.mark.parametrize("header_fields", ["", " tts=xai speech_tags=supported", " tts=openai speech_tags=omit", " tts=fish speech_tags=supported", " tts=fish speech_tags=omit"])
def test_compact_modes_and_literal_task_load_real_skill_once(tmp_path, monkeypatch, header_fields):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from agent.skill_commands import reload_skills

    home = tmp_path / "hermes"
    skill = home / "skills" / "switchboard-voice" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: switchboard-voice\ndescription: Goblin reply rules\n---\nRule: text is silent; voice uses current UID.\n")
    (home / "config.yaml").write_text("skills:\n  disabled: []\n")
    monkeypatch.chdir(tmp_path)
    token = set_hermes_home_override(str(home))
    reload_skills()
    try:
        agent = SimpleNamespace(platform="cli")
        raw = f"[goblin mode='text' uid={UID}{header_fields}] Quote \"hi\".\n\tKeep $HOME and `literal` 😊"
        goblin.bind_request(agent, raw)
        assert agent._goblin_request["mode"] == "text"
        api = goblin.load_request_skill(agent, raw, [])
        assert api.startswith(raw + "\n\n")
        assert "Rule: text is silent" in api
        history = [{"role":"user", "content":raw, "api_content":api}]
        voice = f"[goblin mode='voice' uid={UID}{header_fields}] Next task"
        goblin.bind_request(agent, voice)
        assert agent._goblin_request["mode"] == "voice"
        assert goblin.load_request_skill(agent, voice, history) == voice
        assert "Rule: text is silent" in goblin.load_request_skill(agent, voice, [])
        skill.write_text(skill.read_text() + "Updated rule.\n")
        assert "Updated rule." in goblin.load_request_skill(agent, voice, history)
        skill.unlink()
        with pytest.raises(RuntimeError, match="installed switchboard-voice"):
            goblin.load_request_skill(agent, voice, [])
    finally:
        reset_hermes_home_override(token)
        reload_skills()


@pytest.mark.parametrize(("mode", "settings", "spoken"), [
    ("voice", "tts=xai speech_tags=supported", True),
    ("text", "tts=xai speech_tags=supported", True),
    ("text", "tts=xai speech_tags=omit", False),
    ("voice", "tts=openai speech_tags=omit", False),
])
def test_tag_repair_is_scoped_to_spoken_answers_and_precedes_history(mode, settings, spoken):
    from agent.turn_finalizer import apply_llm_output_transform

    agent = SimpleNamespace(platform="cli", model="test", session_id="test")
    raw = f"[goblin mode='{mode}' uid={UID} {settings}] Test"
    goblin.bind_request(agent, raw)
    text = "[sigh] [soft-laugh] [whisper]Ganz leise. Noch ein Satz.[/whisper] [soft]Ruhig.[/soft] [breath]"
    expected = "[sigh] [soft-laugh] <whisper>Ganz leise. Noch ein Satz.</whisper> <soft>Ruhig.</soft> [breath]"
    frame = f"```text\n[V uid={UID}]\n{{}}\n[/V]\n```" if mode == "voice" else "{} `[soft]Code[/soft]`"
    logger = logging.getLogger(__name__)
    answer, replaced, _ = apply_llm_output_transform(agent, frame.format(text), turn_id="first", logger=logger)
    assert not replaced  # A replacement redraw would duplicate the entire [V] envelope.
    assert answer == frame.format(expected if spoken else text)
    goblin.bind_request(agent, "An ordinary CLI request")
    assert apply_llm_output_transform(agent, text, turn_id="next", logger=logger)[0] == text


def test_spoken_envelope_split_at_every_character_reaches_cli_and_observer_once():
    from agent.stream_delivery import StreamDeliveryMixin

    class Sink(StreamDeliveryMixin):
        platform = "cli"
        _stream_callback = None
        _strip_think_blocks = staticmethod(str)

        def _enqueue_stream_hook(self, event, **data):
            assert event == "on_stream_delta"
            observer.append(data["delta"])

    agent = Sink()
    terminal, observer = [], []
    agent.stream_delta_callback = terminal.append
    goblin.bind_request(agent, f"[goblin mode='voice' uid={UID} tts=xai speech_tags=supported] Test")
    agent._reset_stream_delivery_tracking()
    opening = f"```text\n[V uid={UID}]\n[sigh] "
    style = "[whisper]Ganz leise. Weiter.[/whisper]"
    tail = " [soft-laugh] Fertig.\n[/V]\n```"
    for char in opening + style[:-1]:
        agent._fire_stream_delta(char)
    assert "".join(terminal) == opening
    for char in style[-1] + tail:
        agent._fire_stream_delta(char)
    assert "".join(observer) == "".join(terminal) == opening + "<whisper>Ganz leise. Weiter.</whisper>" + tail


def test_only_catalog_tags_change_and_invalid_pairs_leave_the_words():
    from speech.synthesis.xai_tags import normalize_xai_tags

    literal = "`[soft]example[/soft]` [soft](url) [soft]: url [[soft]] [unknown] <a>HTML</a>"
    text = "[soft]Ruhig [whisper]weiter.[/whisper][/soft] [slow]Eins.</slow> <chuckle/> [soft]Ende."
    fixed = "<soft>Ruhig weiter.</soft> <slow>Eins.</slow> [chuckle] Ende."
    assert normalize_xai_tags(text + " " + literal) == fixed + " " + literal
    assert normalize_xai_tags(fixed + " " + literal) == fixed + " " + literal
    assert normalize_xai_tags("[whisper]Hallo.[/soft] [sigh]") == "Hallo. [sigh]"


def test_invalid_headers_ordinary_cli_and_subagents_do_not_load_skill():
    agent = SimpleNamespace(platform="cli")
    for raw in ("ordinary", f"[goblin mode='other' uid={UID}] task", "[goblin mode='text' uid=invalid] task",
                f"[goblin mode='text' uid={UID} clarify=http://attacker] task"):
        goblin.bind_request(agent, raw)
        assert not hasattr(agent, "_goblin_request")
        assert goblin.load_request_skill(agent, raw, []) == raw
    agent.platform = "subagent"
    raw = f"[goblin mode='text' uid={UID}] task"
    goblin.bind_request(agent, raw)
    assert goblin.load_request_skill(agent, raw, []) == raw
