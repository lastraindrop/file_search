"""Regression checks for the second review pass."""

import asyncio
import builtins
import contextlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

import web_app
from file_cortex_core import (
    ContextFormatter,
    FileUtils,
    PathValidator,
    config,
    file_io,
    process_utils,
    search_generator,
)
from routers import action_routes, common, project_routes, ws_routes


def test_shutdown_failure_keeps_handle_and_pid_reuse_is_safe(monkeypatch):
    """A stale handle cannot stop its replacement or unregister a live process."""
    registry = common.ProcessManager()
    monkeypatch.setattr(common, "process_manager", registry)
    child = Mock(pid=734)
    child.poll.return_value = None
    registry.register(child.pid, child)
    stop = Mock(side_effect=PermissionError("busy"))
    monkeypatch.setattr(process_utils, "stop_child", stop)
    assert not process_utils.terminate_process(734, Mock(pid=734))
    assert not process_utils.terminate_process(735)
    stop.assert_not_called()
    web_app._shutdown_tracked_processes()
    stop.assert_called_once_with(child)
    assert registry.get(734) is child


def test_stream_cleanup_retains_live_process(project_client, mock_project, monkeypatch):
    """Check the WS error path using only a mocked registry and child."""
    registry = common.ProcessManager()
    monkeypatch.setattr(common, "process_manager", registry)
    monkeypatch.setattr(ws_routes, "process_manager", registry)
    child = Mock(pid=734, stdout=None)
    child.poll.return_value = None
    child.wait.side_effect = OSError("wait failed")
    stop = Mock(side_effect=PermissionError("busy"))
    monkeypatch.setattr(process_utils, "stop_child", stop)
    monkeypatch.setattr(ws_routes.ActionBridge, "create_process", Mock(return_value=child))
    url = f"/ws/actions/execute?project_path={mock_project}&tool_name=Lint&path={mock_project}"
    with project_client.websocket_connect(url) as socket:
        assert socket.receive_json()["pid"] == child.pid
        assert "error" in socket.receive_json()
        assert socket.receive_json()["status"] == "DONE"
    stop.assert_called_once_with(child)
    assert registry.get(child.pid) is child


def test_writer_does_not_block_reads_or_lose_edits(clean_config, tmp_path, monkeypatch):
    """A paused writer must preserve concurrent edits and let readers proceed."""
    dm = clean_config
    path = str(tmp_path)
    dm.get_project_data_obj(path)
    entered, resume = threading.Event(), threading.Event()

    @contextlib.contextmanager
    def paused_lock(_path):
        entered.set()
        assert resume.wait(5)
        yield

    monkeypatch.setattr(config, "_config_file_lock", paused_lock)
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(dm.add_to_recent, path)
        try:
            assert entered.wait(2)
            reader = pool.submit(dm.resolve_project_root, path)
            assert reader.result(timeout=2) == PathValidator.norm_path(path)
            dm.get_project_data_obj(path).notes["key"] = "during save"
        finally:
            resume.set()
        writer.result(timeout=2)
    dm.save()
    dm.load()
    assert dm.get_project_data_obj(path).notes["key"] == "during save"


@pytest.mark.parametrize("operation", ["summary", "resolve"])
def test_slow_paths_do_not_hold_state_lock(clean_config, tmp_path, monkeypatch, operation):
    """A stalled filesystem call should not block other project lookups."""
    dm = clean_config
    path = str(tmp_path)
    dm.get_project_data_obj(path)
    dm.config.pinned_projects.append(path)
    entered, resume = threading.Event(), threading.Event()

    def slow(*_args):
        entered.set()
        return resume.wait(5)

    with ThreadPoolExecutor(2) as pool:
        if operation == "summary":
            monkeypatch.setattr(os.path, "exists", slow)
            worker = pool.submit(dm.get_workspaces_summary)
        else:
            monkeypatch.setattr(PathValidator, "is_safe", slow)
            worker = pool.submit(dm.resolve_project_root, path)
        try:
            assert entered.wait(2)
            pool.submit(dm.get_project_data_obj, path).result(timeout=2)
        finally:
            resume.set()
        worker.result(timeout=2)


def test_batch_resolves_each_target_and_root_once(tmp_path, monkeypatch):
    """Keep per-target checks while sharing root resolution."""
    real = Path.resolve
    calls = []

    def counted(path, *args, **kwargs):
        calls.append(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)
    safe = PathValidator.for_root(tmp_path)
    assert all(safe(tmp_path / str(i)) for i in range(25))
    assert not safe(tmp_path.parent / "outside")
    assert calls.count(tmp_path) == 1
    assert len(calls) == 27


def test_repair_is_local_and_warning_visible(clean_config, tmp_path):
    """Recover valid siblings and retain the original bytes."""
    dm = clean_config
    root = str(tmp_path)
    raw = json.dumps({
        "projects": {
            root: {"notes": {"ok": "keep", "bad": []}, "tags": {"f": ["one", 7, None]}},
            str(tmp_path / "bad"): False,
        },
        "recent_projects": [None, root, 8],
        "global_settings": {"token_ratio": -1, "theme": "light"},
    })
    dm.config_path.write_text(raw, encoding="utf-8")
    dm.load()
    assert project_routes.get_workspaces(dm)["config_warning"]
    assert dm.config.recent_projects == [PathValidator.norm_path(root)]
    assert dm.config.global_settings.theme == "light"
    assert len(dm.config.projects) == 1
    dm.save()
    dm.load()
    assert dm.get_project_data_obj(root).notes == {"ok": "keep"}
    assert dm.get_project_data_obj(root).tags == {"f": ["one"]}
    assert next(tmp_path.glob("*.corrupt-*")).read_text(encoding="utf-8") == raw


@pytest.mark.parametrize("raw", ["{", '{"projects": false}', "null"])
def test_unrecoverable_load_blocks_overwrite(clean_config, raw):
    """Reject writes when the original state could not be loaded."""
    dm = clean_config
    dm.config_path.write_text(raw, encoding="utf-8")
    dm.load()
    with pytest.raises(ValueError, match="disabled"):
        dm.save()
    assert dm.config_path.read_text(encoding="utf-8") == raw


def test_budget_covers_expansion_and_blueprint(tmp_path, monkeypatch):
    """Enforce limits before a partial result reaches a consumer."""
    for i in range(6):
        (tmp_path / str(i)).touch()
    monkeypatch.setattr(file_io, "MAX_SCAN_ENTRIES", 3)
    with pytest.raises(file_io.ScanLimitError):
        list(FileUtils.walk_filtered(tmp_path, []))
    with pytest.raises(file_io.ScanLimitError):
        FileUtils.flatten_paths([str(tmp_path)])
    with pytest.raises(file_io.ScanLimitError):
        ContextFormatter.to_xml([], root_dir=str(tmp_path))
    stop = threading.Event()
    stop.set()
    assert FileUtils.flatten_paths([str(tmp_path / "1")], stop_event=stop) == []
    assert not list(FileUtils.walk_filtered(tmp_path, [], stop_event=stop))
    assert not ContextFormatter.to_markdown([str(tmp_path)], stop_event=stop)


@pytest.mark.asyncio
async def test_disconnect_cancels_scan():
    """The worker must see an HTTP client disconnect."""
    stopped = threading.Event()

    def work(stop):
        if stop.wait(3):
            stopped.set()

    request = Mock(is_disconnected=AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as exc:
        await action_routes._run_scan(request, work)
    assert exc.value.status_code == 499
    assert await asyncio.to_thread(stopped.wait, 2)


@pytest.mark.parametrize("gitignore", [True, False])
def test_git_is_pruned_except_explicit_selection(tmp_path, gitignore):
    """Implicit scans omit Git metadata; explicit paths remain selectable."""
    git = tmp_path / ".git"
    git.mkdir()
    hidden = git / "config"
    hidden.write_text("secret", encoding="utf-8")
    src = tmp_path / "source"
    src.touch()
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / ".git").touch()
    root = str(tmp_path)
    assert FileUtils.get_project_items(root, [], gitignore) == [str(src)]
    assert FileUtils.flatten_paths([root], root, [], gitignore) == [str(src)]
    assert FileUtils.flatten_paths([str(hidden)], root, [], gitignore) == [str(hidden)]
    assert not list(search_generator(tmp_path, "secret", "content", "", use_gitignore=gitignore))
    assert len(list(search_generator(git, "config", "exact", ""))) == 1
    assert ".git" not in FileUtils.generate_ascii_tree(tmp_path, "", gitignore)


@pytest.mark.parametrize("mode", ["regex", "unknown"])
def test_invalid_query_never_inverts_into_all(project_client, mock_project, mode):
    """Keep library compatibility and send errors to interactive callers."""
    assert not list(search_generator(mock_project, "[", mode, "", is_inverse=True))
    url = f"/ws/search?path={mock_project}&query=%5B&mode={mode}&inverse=true"
    with project_client.websocket_connect(url) as socket:
        assert socket.receive_json()["status"] == "ERROR"
        assert socket.receive_json()["status"] == "DONE"


def test_regex_is_path_only_and_empty_regex_honors_tags(tmp_path, monkeypatch):
    """Do not read contents or skip tags during path regex search."""
    (tmp_path / "a.txt").write_text("only_content", encoding="utf-8")
    (tmp_path / "b.py").touch()
    reader = Mock(side_effect=AssertionError("path mode must not read files"))
    monkeypatch.setattr(FileUtils, "read_text_smart", reader)
    assert not list(search_generator(tmp_path, "only_content", "regex", ""))
    for inverse, name in [(False, "a.txt"), (True, "b.py")]:
        hits = search_generator(
            tmp_path, "", "regex", "", positive_tags=["txt"], is_inverse=inverse
        )
        assert [row["name"] for row in hits] == [name]
    reader.assert_not_called()


def test_inverse_content_distinguishes_empty_failed_and_oversized(tmp_path, monkeypatch):
    """Only a successfully inspected empty file is a verified nonmatch."""
    denied = tmp_path / "denied"
    denied.touch()
    (tmp_path / "empty").touch()
    (tmp_path / "large").write_bytes(b"x" * (1024 * 1024 + 1))
    original = builtins.open

    def guarded(path, *args, **kwargs):
        if Path(path) == denied:
            raise PermissionError("mock denial")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)
    hits = search_generator(tmp_path, "absent", "content", "", is_inverse=True, max_size_mb=1)
    assert [(row["name"], row["match_type"]) for row in hits] == [("empty", "Inverse Match")]
    assert not list(search_generator(tmp_path, "x", "content", "", is_inverse=True, max_size_mb=0))
