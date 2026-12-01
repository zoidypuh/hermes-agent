"""Install-owner opt-in sharing must not widen ordinary profile storage."""
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from hermes_constants import set_hermes_home_override, reset_hermes_home_override
from tools.memory_tool_store import MemoryStore


def setup_root(tmp_path, monkeypatch, shared=True):
    root = tmp_path / '.hermes'
    root.mkdir()
    (root / 'config.yaml').write_text(
        f'memory:\n  shared_user_profile: {str(shared).lower()}\n  user_char_limit: 3000\n')
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(root))
    for name in ['one', 'two']:
        home = root / 'profiles' / name
        home.mkdir(parents=True)
        (home / 'config.yaml').write_text('memory:\n  user_char_limit: 10\n')
    return root


def test_shared_file_limit_and_frozen_prompt(tmp_path, monkeypatch):
    root = setup_root(tmp_path, monkeypatch)
    token = set_hermes_home_override(root / 'profiles/one')
    try:
        store = MemoryStore(user_char_limit=10)
        store.load_from_disk()
        frozen = dict(store._system_prompt_snapshot)
        assert store.user_char_limit == 3000
        assert store._path_for('user') == root / 'memories/USER.md'
        assert store._path_for('memory') == root / 'profiles/one/memories/MEMORY.md'
        assert store.add('user', 'User prefers German explanations')['success']
        assert store._system_prompt_snapshot == frozen
    finally:
        reset_hermes_home_override(token)
    token = set_hermes_home_override(root / 'profiles/two')
    try:
        second = MemoryStore()
        second.load_from_disk()
        assert second.user_entries == ['User prefers German explanations']
    finally:
        reset_hermes_home_override(token)


def test_no_opt_in_keeps_profile_isolation(tmp_path, monkeypatch):
    root = setup_root(tmp_path, monkeypatch, shared=False)
    token = set_hermes_home_override(root / 'profiles/one')
    try:
        store = MemoryStore(user_char_limit=17)
        assert store.user_char_limit == 17
        assert store._path_for('user') == root / 'profiles/one/memories/USER.md'
    finally:
        reset_hermes_home_override(token)


def test_parallel_profile_writers_preserve_both_changes(tmp_path, monkeypatch):
    root = setup_root(tmp_path, monkeypatch)
    (root / 'memories').mkdir()
    (root / 'memories/USER.md').write_text('')
    gate = threading.Barrier(2)

    def write(name):
        token = set_hermes_home_override(root / 'profiles' / name)
        try:
            store = MemoryStore()
            store.load_from_disk()
            gate.wait(timeout=5)
            return store.add('user', f'Preference from {name}')
        finally:
            reset_hermes_home_override(token)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(write, ['one', 'two']))
    assert all(r['success'] for r in results)
    text = (root / 'memories/USER.md').read_text()
    assert 'Preference from one' in text and 'Preference from two' in text
