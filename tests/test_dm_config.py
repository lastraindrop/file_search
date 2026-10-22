"""Tests for DataManager configuration persistence and threading."""

import os
import pathlib
import threading

import pytest

from file_cortex_core import DataManager, PathValidator
from file_cortex_core.config import _merge_config_values

# -----------------------------------------------------------------------------
# 1. Singleton & Initialization
# -----------------------------------------------------------------------------

def test_dm_singleton_and_defaults(clean_config):
    """Verify DataManager singleton residency and default schema."""
    dm = clean_config
    dm2 = DataManager()
    assert dm is dm2
    assert dm.config.global_settings is not None
    assert isinstance(dm.config.projects, dict)

def test_core_exports_include_get_app_dir():
    """Public package exports should include get_app_dir consistently."""
    import file_cortex_core

    assert hasattr(file_cortex_core, "get_app_dir")
    assert isinstance(file_cortex_core.get_app_dir(), pathlib.Path)

# -----------------------------------------------------------------------------
# 2. Persistence Symmetry & Atomicity (C3)
# -----------------------------------------------------------------------------

def test_dm_save_load_symmetry(clean_config, mock_project):
    """C3: Verify that complex project settings persist across reloads."""
    dm = clean_config
    p_str = str(mock_project)
    dm.update_project_settings(p_str, {"excludes": "*.log *.bak", "max_search_size_mb": 99})
    dm.save()

    DataManager.reset()
    dm_new = DataManager()
    dm_new.load()

    proj = dm_new.get_project_data(p_str)
    assert proj["excludes"] == "*.log *.bak"
    assert proj["max_search_size_mb"] == 99

def test_dm_save_concurrency_stress(clean_config, mock_project):
    """Verify lock integrity under concurrent save load."""
    dm = clean_config
    p = str(mock_project)

    def worker(i):
        # Whitelisted keys update
        dm.update_project_settings(p, {"search_settings": {"q": i}})
        dm.save()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Reload and ensure not corrupted
    dm.load()
    assert len(dm.config.projects) >= 1


def test_dm_save_merges_independent_stale_instances(clean_config, mock_project, tmp_path):
    """Independent processes must not overwrite each other's unrelated edits."""
    dm_one = DataManager.create()
    dm_two = DataManager.create()
    first_project = str(mock_project)
    second_project = str(tmp_path / "second_project")

    dm_one.update_project_settings(first_project, {"excludes": "first-only"})
    dm_two.update_project_settings(second_project, {"excludes": "second-only"})

    DataManager.reset()
    merged = DataManager()
    assert merged.get_project_data(first_project)["excludes"] == "first-only"
    assert merged.get_project_data(second_project)["excludes"] == "second-only"


def test_three_way_merge_preserves_concurrent_dict_add_after_local_delete():
    """A local dict deletion must not become an invalid None value on merge."""
    merged = _merge_config_values(
        {"tools": {"old": "command"}},
        {"tools": {}},
        {"tools": {"old": "command", "new": "other-command"}},
    )
    assert merged == {"tools": {"new": "other-command"}}


def test_dm_save_keeps_project_config_references_live(clean_config, mock_project):
    """Regression: save() must not orphan long-held ProjectConfig references.

    The desktop GUI holds the object returned by get_project_data_obj() for
    the whole session. save() used to rebind self.config wholesale via
    model_validate(merged), silently detaching that object so every later
    mutation (staging list, excludes, ...) was lost on the next save.
    """
    dm = clean_config
    p = str(mock_project)
    proj = dm.get_project_data_obj(p)
    # Any unrelated save (add_to_recent, tags, another project, ...) must
    # not detach the reference held above.
    dm.add_to_recent(p)
    proj.excludes = "GUI_EDIT"
    proj.staging_list.append("staged_file.txt")
    dm.save()

    DataManager.reset()
    reloaded = DataManager().get_project_data(p)
    assert reloaded["excludes"] == "GUI_EDIT"
    assert "staged_file.txt" in reloaded["staging_list"]

# -----------------------------------------------------------------------------
# 3. Project Ops (Groups, Favorites, categories)
# -----------------------------------------------------------------------------

def test_dm_group_management(clean_config, mock_project):
    """Consolidated: Add -> Remove -> List logic for favorite groups."""
    dm = clean_config
    p = str(mock_project)
    # C1 Critical: Pass absolute paths to ensure norm_path resolves to the correct project location
    files = [str(mock_project / "src" / "main.py"), str(mock_project / "README.md")]

    # Add
    dm.add_to_group(p, "Default", files)
    proj = dm.get_project_data(p)
    assert len(proj["groups"]["Default"]) == 2

    # Remove
    dm.remove_from_group(p, "Default", [files[0]])
    proj = dm.get_project_data(p)
    assert len(proj["groups"]["Default"]) == 1
    found = [PathValidator.norm_path(x) for x in proj["groups"]["Default"]]
    assert PathValidator.norm_path(files[1]) in found

def test_dm_categorizer_logic(clean_config, mock_project):
    """Verify quick categories validation."""
    dm = clean_config
    p = str(mock_project)
    with pytest.raises(ValueError):
        # Traversal check
        dm.update_quick_categories(p, {"Evil": "../../etc"})

    dm.update_quick_categories(p, {"Logs": "logs"})
    assert dm.get_project_data(p)["quick_categories"]["Logs"] == "logs"


def test_dm_quick_categories_segment_traversal(clean_config, mock_project):
    r"""BUG-B1: traversal check must use path segments, not a substring.

    Legitimate names containing a '..' substring (e.g. 'v2..0', 'my..dir')
    must be accepted, while real traversal ('a/../b', '..\\x', bare '..')
    must still be rejected.
    """
    dm = clean_config
    p = str(mock_project)

    # Legitimate names with a '..' substring are NOT traversal and must pass.
    dm.update_quick_categories(
        p, {"Version": "v2..0", "Nested": "my..dir/sub"}
    )
    data = dm.get_project_data(p)
    assert data["quick_categories"]["Version"] == "v2..0"
    assert data["quick_categories"]["Nested"] == "my..dir/sub"

    # Real traversal (all separator forms) must still be rejected.
    for evil in ("../etc", "a/../b", "..\\x", ".."):
        with pytest.raises(ValueError, match="illegal"):
            dm.update_quick_categories(p, {"Bad": evil})

# -----------------------------------------------------------------------------
# 4. Global Settings & History
# -----------------------------------------------------------------------------

def test_dm_global_settings_and_history(clean_config, mock_project):
    """Consolidated: History tracking and global settings update."""
    dm = clean_config
    p_path = PathValidator.norm_path(str(mock_project / "another_proj"))
    if not os.path.exists(p_path):
        os.makedirs(p_path, exist_ok=True)

    dm.add_to_recent(p_path)
    found_recent = [PathValidator.norm_path(x) for x in dm.config.recent_projects]
    assert p_path in found_recent

    dm.update_global_settings({"preview_limit_mb": 4.0})
    assert dm.config.global_settings.preview_limit_mb == 4.0
