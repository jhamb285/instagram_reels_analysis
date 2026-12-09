"""The Mac editor launcher: the pre-edit copy, discard, and the folder checks. No Studio and no network."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("wmv_editor", Path(__file__).parents[2] / "scripts" / "wmv_editor.py")
editor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(editor)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "wmv-hyperframes"
    folder = root / "videos" / "recreate" / "I-1-test"
    (folder / "compositions").mkdir(parents=True)
    (folder / "index.html").write_text("<p>before</p>")
    (folder / "compositions" / "scene.html").write_text("scene")
    (folder / "renders").mkdir()
    (folder / "renders" / "old.mp4").write_bytes(b"video")
    monkeypatch.setattr(editor, "ROOT", root)
    monkeypatch.setattr(editor, "EDITS", tmp_path / "edits")
    return folder


def test_should_refuse_folders_outside_videos(project):
    for bad in ("", "../etc", "videos/../x", "/abs/path", "videos/missing"):
        with pytest.raises(editor.EditorError):
            editor.project_path(bad)
    assert editor.project_path("videos/recreate/I-1-test") == project.resolve()


def test_should_keep_the_first_copy_for_the_whole_edit(project):
    first = editor.take_backup(7, project)
    (project / "index.html").write_text("<p>after</p>")
    assert editor.take_backup(7, project) == first
    assert (first / "project" / "index.html").read_text() == "<p>before</p>"
    assert not (first / "project" / "renders").exists()  # finished videos are not copied


def test_should_put_everything_back_on_discard(project):
    editor.take_backup(7, project)
    (project / "index.html").write_text("<p>after</p>")
    (project / "compositions" / "scene.html").unlink()
    (project / "compositions" / "added.html").write_text("new")
    assert editor.restore_backup(7, project.resolve()) == 2
    assert (project / "index.html").read_text() == "<p>before</p>"
    assert (project / "compositions" / "scene.html").read_text() == "scene"
    assert not (project / "compositions" / "added.html").exists()
    assert (project / "renders" / "old.mp4").read_bytes() == b"video"  # left alone
    with pytest.raises(editor.EditorError):
        editor.restore_backup(7, project.resolve())  # the edit is closed


def test_should_take_a_fresh_copy_after_the_edit_is_closed(project):
    first = editor.take_backup(7, project)
    editor.close_edit(7)
    (project / "index.html").write_text("<p>rendered edit</p>")
    import time
    time.sleep(1.1)
    second = editor.take_backup(7, project)
    assert second != first and (second / "project" / "index.html").read_text() == "<p>rendered edit</p>"
