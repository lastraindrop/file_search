import json
import os
import subprocess
import zipfile
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

from file_cortex_core import FileOps, FileUtils, PathValidator


def test_termination_failure_retains_live_process(monkeypatch):
    """Never report success or unregister a process that is still alive."""
    from routers import action_routes as routes
    from routers.common import ProcessManager
    from routers.schemas import ProcessTerminateRequest

    proc = Mock(pid=123)
    proc.poll.return_value = None
    registry = ProcessManager()
    registry.register(proc.pid, proc)
    monkeypatch.setattr(routes, "process_manager", registry)
    stop = Mock(side_effect=PermissionError("denied"))
    monkeypatch.setattr(routes, "_stop_registered_process", stop)
    request = ProcessTerminateRequest(pid=proc.pid)
    assert routes.api_terminate_process(request)["status"] == "error"
    assert registry.get(proc.pid) is proc
    stop.assert_called_once_with(proc)
    proc.poll.return_value = 0
    assert routes.api_terminate_process(request)["status"] == "ok"
    assert registry.get(proc.pid) is None


def test_termination_timeout_escalates(monkeypatch):
    """Check escalation using only mocked process handles and OS calls."""
    from routers import action_routes as routes

    proc = Mock(pid=123)
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("test", 2), 0]
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=OSError("unavailable")))
    monkeypatch.setattr(os, "getpgid", lambda pid: 42, raising=False)
    routes._stop_registered_process(proc)
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()
    assert proc.wait.call_count == 2


def test_invalid_member_leaves_no_destination(tmp_path):
    """Do not create destination parents until member checks succeed."""
    archive = tmp_path / "invalid.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("ok", "ok")
        bundle.writestr("../invalid", "bad")
    with pytest.raises(ValueError):
        FileOps.extract_archive(str(archive), str(tmp_path / "new" / "dst"), str(tmp_path))
    assert not (tmp_path / "new").exists()


def test_retry_owned_lock_after_release_failure(tmp_path, monkeypatch):
    """An old lock we failed to release must not block the next save."""
    from file_cortex_core import config

    path = tmp_path / "config.json"
    lock = tmp_path / "config.json.lock"
    with monkeypatch.context() as patch:
        patch.setattr(type(path), "unlink", Mock(side_effect=PermissionError()))
        with config._config_file_lock(path):
            original = lock.read_bytes()
    assert lock.exists()
    with config._config_file_lock(path):
        assert lock.read_bytes() != original
    assert not lock.exists()


def test_field_repair_preserves_other_projects(tmp_path, monkeypatch):
    """Keep valid project notes even if another setting exceeds its range."""
    from file_cortex_core import config

    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "_CONFIG_FILE", path)
    key = PathValidator.norm_path(tmp_path)
    other = PathValidator.norm_path(tmp_path / "other")
    path.write_text(json.dumps({"projects": {
        key: {"max_search_size_mb": -1, "notes": {"a": "kept"}},
        other: {"notes": {"b": "also kept"}},
    }}))
    dm = config.DataManager.create()
    assert dm.config.projects[key].max_search_size_mb == 10
    dm.save()
    projects = json.loads(path.read_text())["projects"]
    assert projects[key]["notes"]["a"] == "kept"
    assert projects[other]["notes"]["b"] == "also kept"
    assert list(tmp_path.glob("config.json.corrupt-*"))


def test_xml_and_snippet_bounds(tmp_path):
    """Keep XML parseable and center bounded snippets near their match."""
    from file_cortex_core.context import ContextFormatter
    from file_cortex_core.search import ContentMatcher, PathMatcher, SearchQuery

    text = ContextFormatter._cdata("a\x01b\x0b]]>c")
    assert ElementTree.fromstring(f"<x><![CDATA[{text}]]></x>").text == "a�b�]]>c"
    path = tmp_path / "large.txt"
    path.write_text("a" * 50000 + "needle" + "b" * 50000)
    query = SearchQuery(mode="content", text="needle")
    match, snippet = ContentMatcher(query, PathMatcher(query)).match_file(path)
    assert match and "needle" in snippet and len(snippet) <= 512


@pytest.mark.parametrize("bad", ["", ".", "src/..", "../other", r"\\?\relative"])
def test_selection_validated_before_first_operation(project_client, mock_project, monkeypatch, bad):
    """Reject the complete selection before dispatching any operation."""
    calls = []
    monkeypatch.setattr(FileOps, "delete_file", calls.append)
    monkeypatch.setattr(FileOps, "archive_selection", lambda *args: calls.append(args))
    paths = ["README.md", bad]
    root = str(mock_project)
    assert project_client.post("/api/fs/delete", json={
        "paths": paths, "project_path": root,
    }).status_code in (400, 403)
    assert project_client.post("/api/fs/archive", json={
        "paths": paths, "project_root": root, "output_name": "out.zip",
    }).status_code in (400, 403)
    assert not calls


def test_relative_operations_use_project(project_client, tmp_path, mock_project, monkeypatch):
    """Resolve all relative inputs against the registered workspace."""
    monkeypatch.chdir(tmp_path)
    sentinel = tmp_path / "README.md"
    sentinel.write_text("outside")
    root = str(mock_project)
    assert project_client.post("/api/fs/archive", json={
        "paths": ["README.md"], "project_root": root, "output_name": "out.zip",
    }).status_code == 200
    with zipfile.ZipFile(mock_project / "out.zip") as archive:
        assert archive.read("README.md") == (mock_project / "README.md").read_bytes()
    assert project_client.post("/api/fs/rename", json={
        "project_path": root, "path": "README.md", "new_name": "new.md",
    }).status_code == 200
    assert (mock_project / "new.md").exists()
    assert project_client.post("/api/fs/delete", json={
        "project_path": root, "paths": ["new.md"],
    }).status_code == 200
    assert not (mock_project / "new.md").exists()
    assert sentinel.read_text() == "outside"


def test_links_pruned_and_archive_aborted(tmp_path):
    """Verify native directory links cannot escape during traversal or archiving."""
    root = tmp_path / "project"
    selected = root / "selection"
    selected.mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    (other / "outside").touch()
    link = selected / "link"
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(other)], check=True)
    else:
        link.symlink_to(other, target_is_directory=True)
    assert PathValidator.is_link(link)
    assert not list(FileUtils.walk_filtered(root, []))
    assert not FileUtils.flatten_paths([str(selected)], str(root))
    with pytest.raises(ValueError, match="linked"):
        FileOps.archive_selection([str(selected)], str(root / "out.zip"), str(root))
    assert not (root / "out.zip").exists()
    assert not list(root.glob(".fctx_archive_*"))


def test_archive_limits_and_invalid_template(project_client, mock_project, monkeypatch):
    """Return client errors and avoid publishing incomplete archives."""
    monkeypatch.setattr("file_cortex_core.actions.MAX_ZIP_TOTAL_BYTES", 1)
    root = str(mock_project)
    assert project_client.post("/api/fs/archive", json={
        "project_root": root, "paths": ["src"], "output_name": "large.zip",
    }).status_code == 400
    assert not (mock_project / "large.zip").exists()
    assert project_client.post("/api/fs/batch_rename", json={
        "project_path": root, "paths": ["README.md"], "pattern": "READ", "replacement": r"\1",
    }).status_code == 400


def test_pin_rejects_sensitive_directory(api_client, tmp_path):
    """Keep project registration restrictions when pinning a directory."""
    sensitive = tmp_path / ".git"
    sensitive.mkdir()
    assert api_client.post("/api/workspaces/pin", json={"path": str(sensitive)}).status_code == 403
