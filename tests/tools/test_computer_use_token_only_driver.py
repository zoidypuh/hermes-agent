"""New drivers require snapshot tokens, while older drivers accept index plus token."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.computer_use.cua_backend import CuaDriverBackend


def backend_for(properties):
    backend = CuaDriverBackend.__new__(CuaDriverBackend)
    backend._set_active_target({"pid": 42, "window_id": 7})
    backend._session_id = 'test-session'
    backend._snapshot_tokens = {0: 's00000001:0'}
    backend._session = SimpleNamespace(
        supports_input_property=lambda tool, prop: prop in properties,
        supports_input_value=lambda tool, prop, value: False,
        supports_capability=lambda *args, **kw: False,
        call_tool=Mock(return_value={'data': 'done', 'structuredContent': {}, 'isError': False}),
    )
    return backend


@pytest.mark.parametrize('legacy_index', [False, True])
@pytest.mark.parametrize('action', ['click', 'set_value'])
def test_element_action_uses_driver_addressing_contract(legacy_index, action):
    properties = {'element_token'} | ({'element_index'} if legacy_index else set())
    backend = backend_for(properties)
    if action == 'click':
        backend.click(element=0)
    else:
        backend.set_value(value='proof', element=0)
    _, args = backend._session.call_tool.call_args.args
    assert args['element_token'] == 's00000001:0'
    assert ('element_index' in args) is legacy_index
    assert args['window_id'] == 7


def test_capture_requests_structured_elements_when_driver_defaults_to_markdown(monkeypatch):
    from tools.computer_use import cua_backend
    monkeypatch.setattr(cua_backend, '_cua_configured_ax_max_elements', lambda: 200)
    backend = backend_for({'full_output'})
    backend._call_capture_tool('get_window_state', backend._gws_args())
    _, args = backend._session.call_tool.call_args.args
    assert args['full_output'] is True
    assert args['max_elements'] == 200


def test_accessible_field_value_survives_capture_payload():
    from tools.computer_use.cua_backend_parse import _parse_elements_from_structured
    from tools.computer_use.tool import _element_to_dict
    elements = _parse_elements_from_structured([{'element_index': 0, 'role': 'Edit',
        'label': 'Input', 'value': 'entered text', 'element_token': 's00000001:0'}])
    assert _element_to_dict(elements[0])['value'] == 'entered text'


def test_window_offset_does_not_become_a_fake_dpi_scale():
    from tools.computer_use.backend import UIElement
    from tools.computer_use.tool import _bounds_hints
    # Real Windows frame at desktop (131, 120), captured as a 1326x887 window image.
    elements = [UIElement(index=0, role="Window", bounds=(131, 120, 1328, 889))]
    scale, note = _bounds_hints(elements, 1326, 887)
    assert scale is None
    assert "captured window screenshot" in note


def test_structured_window_title_survives_capture():
    from tools.computer_use.cua_backend_capture import _tree_and_title
    _, title = _tree_and_title({'structuredContent': {'window_title': 'Diagnostic'}})
    assert title == 'Diagnostic'
