"""Automatic checkpoints can leave a project's generated assets outside the shadow store."""
from pathlib import Path

from agent.checkpoints.manager import CheckpointManager, _project_hash, _ref_name, _run_git, _store_path
from hermes_cli.config import atomic_config_write, read_user_config_raw
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override


def _exclude_media(project: Path) -> None:
    path = get_hermes_home() / "config.yaml"
    cfg = read_user_config_raw(path) if path.exists() else {}
    cfg.setdefault("checkpoints", {})["exclude_extensions_by_project"] = {
        str(project): [".png", ".WAV", ".safetensors"],
    }
    atomic_config_write(path, cfg)


def _snapshot_files(project: Path) -> set[str]:
    ref = _ref_name(_project_hash(str(project)))
    ok, files, err = _run_git(["ls-tree", "-rz", "--name-only", ref], _store_path(), str(project))
    assert ok, err
    return set(files.rstrip("\0").split("\0"))


def test_exclusions_are_scoped_to_profile_and_project_and_combine_with_size_cap(tmp_path):
    project = tmp_path / "studio"
    other = tmp_path / "studio-copy"
    for root in (project, other):
        (root / "out dir").mkdir(parents=True)
        (root / "flow.json").write_text("{}")
        (root / "out dir" / "img.PNG").write_bytes(b"tiny")
        (root / "clip.wav").write_bytes(b"audio")
        (root / "model.safetensors").write_bytes(b"weights")
        (root / "large.bin").write_bytes(b"x" * (1024 * 1024 + 1))
    _exclude_media(project)
    manager = CheckpointManager(enabled=True, max_file_size_mb=1)
    assert manager.ensure_checkpoint(str(project))
    assert _snapshot_files(project) == {"flow.json"}
    expected = {"flow.json", "out dir/img.PNG", "clip.wav", "model.safetensors"}
    assert manager.ensure_checkpoint(str(other))
    assert _snapshot_files(other) == expected
    home = tmp_path / "another-profile"
    home.mkdir()
    token = set_hermes_home_override(home)
    try:
        assert CheckpointManager(enabled=True, max_file_size_mb=1).ensure_checkpoint(str(project))
        assert _snapshot_files(project) == expected
    finally:
        reset_hermes_home_override(token)


def test_older_snapshots_cannot_reintroduce_excluded_files_on_diff_or_rollback(tmp_path):
    project = tmp_path / "studio"
    project.mkdir()
    media, script = project / "frame.png", project / "build.py"
    media.write_bytes(b"original")
    script.write_text("before")
    manager = CheckpointManager(enabled=True, max_file_size_mb=0)
    assert manager.ensure_checkpoint(str(project))
    baseline = manager.list_checkpoints(str(project))[0]["hash"]
    _exclude_media(project)
    media.write_bytes(b"keep me")
    script.write_text("after")
    for path in (media, script):
        manager.record_agent_write(str(path))
    manager.new_turn()
    assert manager.ensure_checkpoint(str(project))
    assert _snapshot_files(project) == {"build.py"}
    diff = manager.diff(str(project), baseline)
    assert diff["success"] and "build.py" in diff["diff"] and "frame.png" not in diff["diff"]
    for safe in (True, False):
        script.write_text("after")
        assert manager.restore(str(project), baseline, safe=safe)["success"]
        assert script.read_text() == "before"
        assert media.read_bytes() == b"keep me"


def test_file_limit_counts_only_checkpoint_candidates(tmp_path, monkeypatch):
    project = tmp_path / "studio"
    project.mkdir()
    _exclude_media(project)
    monkeypatch.setattr("agent.checkpoints.manager._MAX_FILES", 1)
    (project / "generated.PNG").write_bytes(b"image")
    (project / "flow.json").write_text("{}")
    manager = CheckpointManager(enabled=True)
    assert manager.ensure_checkpoint(str(project))
    manager.new_turn()
    (project / "too-many.py").write_text("pass")
    assert not manager.ensure_checkpoint(str(project))
    assert _snapshot_files(project) == {"flow.json"}
