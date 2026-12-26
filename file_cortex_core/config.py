#!/usr/bin/env python3
"""Configuration management module for FileCortex.

Manages application and project configuration with atomic persistence.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import logging.handlers
import os
import pathlib
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Generator
from typing import Any, Final

from pydantic import BaseModel, Field, ValidationError

from .security import PathValidator

# Application constants
APP_NAME: Final = "FileCortex"
MAX_LOG_SIZE: Final = 10 * 1024 * 1024  # 10MB
BACKUP_COUNT: Final = 5
MAX_SAVE_RETRIES: Final = 5
CONFIG_LOCK_TIMEOUT: Final = 10.0
CONFIG_LOCK_STALE_AFTER: Final = 60.0
_MISSING: Final = object()


def _is_process_alive(pid: int) -> bool:
    """Checks whether a process ID is currently alive.

    POSIX uses ``os.kill(pid, 0)`` (signal 0 probes existence). Windows cannot
    use that call: signal 0 is ``CTRL_C_EVENT``, which ``GenerateConsoleCtrlEvent``
    delivers to the process group that shares the probing process's console —
    the caller itself receives a Ctrl+C. The Win32 process-query API is used
    instead.

    Args:
        pid: The process ID to probe.

    Returns:
        True if the process exists and is still running.
    """
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes

    process_query_limited_information = 0x1000
    access_denied = 5
    still_active = 259
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [
        ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32,
    ]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        # ACCESS_DENIED means the process exists but belongs to another
        # user/elevation: treating it as dead would let us break its lock.
        return kernel32.GetLastError() == access_denied
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


_pending_unlocks: dict[pathlib.Path, str] = {}


def _release_config_lock(path: pathlib.Path, owner: str) -> None:
    """Retry transient sharing violations without removing a successor's lock."""
    for attempt in range(3):
        try:
            if path.read_text(encoding="ascii").strip() == owner:
                path.unlink()
            return
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            if attempt < 2:
                time.sleep(0.05)
            else:
                _pending_unlocks[path] = owner
                logger.warning("Will retry releasing configuration lock %s", path, exc_info=True)


@contextlib.contextmanager
def _config_file_lock(config_file: pathlib.Path) -> Generator[None, None, None]:
    """Serializes read-merge-write config updates across local processes."""
    lock_file = config_file.with_suffix(config_file.suffix + ".lock")
    deadline = time.monotonic() + CONFIG_LOCK_TIMEOUT
    owner = f"{os.getpid()}:{uuid.uuid4().hex}"
    pending = _pending_unlocks.pop(lock_file, None)
    if pending is not None:
        _release_config_lock(lock_file, pending)
    while True:
        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, owner.encode("ascii"))
            finally:
                os.close(fd)
            break
        except FileExistsError:
            try:
                lock_owner = lock_file.read_text(encoding="ascii").strip()
                owner_pid = int(lock_owner.split(":", maxsplit=1)[0])
                owner_is_alive = _is_process_alive(owner_pid)
                if (
                    not owner_is_alive
                    and time.time() - lock_file.stat().st_mtime > CONFIG_LOCK_STALE_AFTER
                ):
                    # TOCTOU guard: another process may have broken the same
                    # stale lock and created its OWN lock between our read
                    # and this unlink. Re-read and only delete if the file
                    # still names the same dead owner.
                    if (
                        lock_file.read_text(encoding="ascii").strip() == lock_owner
                    ):
                        lock_file.unlink()
                    continue
            except FileNotFoundError:
                continue
            except ValueError:
                try:
                    stale = (
                        time.time() - lock_file.stat().st_mtime
                        > CONFIG_LOCK_STALE_AFTER
                    )
                except OSError:
                    stale = False
                if stale:
                    with contextlib.suppress(OSError):
                        lock_file.unlink()
                        continue
            except OSError:
                # An unreadable lock may still belong to a live writer.
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for the configuration lock.") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        # PermissionError (e.g. AV software holding the file) must not mask
        # the original exception raised inside the with-block.
        _release_config_lock(lock_file, owner)


def _merge_config_values(base: Any, local: Any, disk: Any, key: str = "") -> Any:
    """Three-way merges independent config edits while preferring local conflicts."""
    if local is _MISSING:
        return disk if base is _MISSING else _MISSING
    if disk is _MISSING:
        return local
    if local == base:
        return disk
    if disk == base or local == disk:
        return local
    if isinstance(base, dict) and isinstance(local, dict) and isinstance(disk, dict):
        merged = {}
        for item_key in base.keys() | local.keys() | disk.keys():
            value = _merge_config_values(
                base.get(item_key, _MISSING),
                local.get(item_key, _MISSING),
                disk.get(item_key, _MISSING),
                item_key,
            )
            if value is not _MISSING:
                merged[item_key] = value
        return merged
    if key in {"staging_list", "recent_projects", "pinned_projects"}:
        return list(dict.fromkeys([*disk, *local]))
    return local


def _update_in_place(dest: Any, source: Any) -> None:
    """Updates Pydantic models in place to preserve external object references."""
    if isinstance(dest, BaseModel) and isinstance(source, BaseModel):
        for field, value in source:
            if hasattr(dest, field):
                curr = getattr(dest, field)
                if isinstance(curr, BaseModel) and isinstance(value, BaseModel):
                    _update_in_place(curr, value)
                elif isinstance(curr, dict) and isinstance(value, dict):
                    for k, v in value.items():
                        if isinstance(curr.get(k), BaseModel) and isinstance(v, BaseModel):
                            _update_in_place(curr[k], v)
                        else:
                            curr[k] = v
                    for k in list(curr.keys()):
                        if k not in value:
                            del curr[k]
                elif isinstance(curr, list) and isinstance(value, list):
                    curr.clear()
                    curr.extend(value)
                else:
                    setattr(dest, field, value)


class SearchSettings(BaseModel):
    """Configuration for search operations."""
    mode: str = "smart"
    case_sensitive: bool = False
    inverse: bool = False
    include_dirs: bool = False


class CollectionProfile(BaseModel):
    """Formatting profile for path collection."""
    prefix: str = ""
    suffix: str = ""
    sep: str = "\\n"


class ProjectConfig(BaseModel):
    """Schema for individual project configuration."""
    excludes: str = (
        ".git .idea __pycache__ venv node_modules .vscode dist build "
        ".DS_Store *.pyc *.png *.jpg *.exe *.dll *.so *.dylib .env .cache"
    )
    max_search_size_mb: int = Field(default=10, ge=1, le=1024)
    staging_list: list[str] = Field(default_factory=list)
    current_group: str = "Default"
    groups: dict[str, list[str]] = Field(default_factory=lambda: {"Default": []})
    notes: dict[str, str] = Field(default_factory=dict)
    tags: dict[str, list[str]] = Field(default_factory=dict)
    sessions: list[dict[str, Any]] = Field(default_factory=list)
    custom_tools: dict[str, str] = Field(
        default_factory=lambda: {
            "Summary": 'python -c "import sys; print(f\'Summary for {sys.argv[1]}\')" {path}',
            "Lint": "python -m py_compile {path}",
        }
    )
    quick_categories: dict[str, str] = Field(
        default_factory=lambda: {"Scripts": "scripts", "Docs": "docs"}
    )
    prompt_templates: dict[str, str] = Field(
        default_factory=lambda: {
            "Code Review": (
                "Please review the following code for logic errors, "
                "potential bugs, and code style. Focus on security and performance. {files}"
            ),
            "Summary": (
                "Please provide a concise summary of the functionality "
                "and purpose of each of the following files. {files}"
            ),
            "Docstring": (
                "Generate professional docstrings for all functions "
                "and classes in these files. {files}"
            ),
        }
    )
    search_settings: SearchSettings = Field(default_factory=SearchSettings)
    collection_profiles: dict[str, CollectionProfile] = Field(
        default_factory=lambda: {
            "Default (@, /)": CollectionProfile(prefix="@", suffix="/", sep="\\n"),
            "RAG Style": CollectionProfile(prefix="file:", suffix="[dir]", sep=" "),
            "Simple List": CollectionProfile(prefix="", suffix="", sep="\\n"),
        }
    )


class GlobalSettings(BaseModel):
    """Global application-wide settings."""
    preview_limit_mb: float = Field(default=1.0, gt=0, le=100)
    token_threshold: int = Field(default=128000, ge=1, le=10_000_000)
    enable_noise_reducer: bool = False
    token_ratio: float = Field(default=4.0, gt=0, le=100)
    theme: str = "dark"
    allowed_extensions: str = ""


class AppConfig(BaseModel):
    """Root configuration schema for FileCortex."""
    last_directory: str = ""
    projects: dict[str, ProjectConfig] = Field(default_factory=dict)
    recent_projects: list[str] = Field(default_factory=list)
    pinned_projects: list[str] = Field(default_factory=list)
    global_settings: GlobalSettings = Field(default_factory=GlobalSettings)


def _recover_config(raw: Any) -> AppConfig:
    """Drop only invalid leaves; reverse index order keeps list locations valid."""
    if not isinstance(raw, dict):
        raise ValueError("Configuration must be an object")
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as error:
        locations = {issue["loc"] for issue in error.errors()}
        for loc in sorted(locations, reverse=True):
            if not loc or loc == ("projects",):
                raise
            parent = raw
            for key in loc[:-1]:
                parent = parent[key]
            if loc[-1] in ("custom_tools", "quick_categories") and len(loc) == 3:
                # Never restore executable templates from defaults on repair.
                parent[loc[-1]] = {}
            else:
                parent.pop(loc[-1])
            logger.warning("Invalid configuration entry omitted: %s", loc)
        return AppConfig.model_validate(raw)


def _setup_logging() -> logging.Logger:
    """Setup logging with rotation."""
    logger = logging.getLogger("FileCortex")

    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)

    log_format = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(log_format)
    logger.addHandler(console_handler)

    log_dir_override = os.environ.get("FCTX_CONFIG_DIR", "").strip()
    log_dir = (
        pathlib.Path(log_dir_override) / "logs"
        if log_dir_override
        else pathlib.Path.home() / ".filecortex" / "logs"
    )
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_dir / "filecortex.log",
            maxBytes=MAX_LOG_SIZE,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(log_format)
        logger.addHandler(file_handler)
    except OSError:
        pass

    logger.info("FileCortex logger initialized")
    return logger


logger = _setup_logging()

_CONFIG_FILE: pathlib.Path | None = None


def get_app_dir() -> pathlib.Path:
    """Returns the application data directory, creating it if necessary.

    Honors the ``FCTX_CONFIG_DIR`` environment variable so containerized and
    multi-instance deployments can relocate the configuration + log store
    (e.g. a mounted volume) without touching the user profile. Falls back to
    ``~/.filecortex`` when unset.
    """
    override = os.environ.get("FCTX_CONFIG_DIR", "").strip()
    app_dir = pathlib.Path(override) if override else pathlib.Path.home() / ".filecortex"
    try:
        app_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.exception("Failed to create app directory")
    return app_dir


def _get_config_file() -> pathlib.Path:
    """Returns the configuration file path (singleton)."""
    global _CONFIG_FILE
    if _CONFIG_FILE is None:
        _CONFIG_FILE = get_app_dir() / "config.json"
    return _CONFIG_FILE


class DataManager:
    """Manages application and project configuration with thread-safe access.

    This class acts as the Single Source of Truth (SSOT) for all settings,
    utilizing Pydantic models for strict validation and atomic file writes
    for persistence.

    Supports both singleton access (``DataManager()``) and explicit instance
    management via ``DataManager.create()`` / ``DataManager.reset()`` for
    testing and dependency injection scenarios.
    """

    _instance: DataManager | None = None
    _lock: threading.RLock = threading.RLock()

    MUTABLE_SETTINGS: Final = frozenset(
        {
            "excludes",
            "max_search_size_mb",
            "staging_list",
            "current_group",
            "prompt_templates",
            "search_settings",
            "custom_tools",
            "quick_categories",
        }
    )

    def __new__(cls) -> DataManager:
        """Creates or returns the singleton instance.

        For dependency injection scenarios where a standalone instance is
        needed, use ``DataManager.create()`` instead.
        """
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._init_data()
            return cls._instance

    def __init__(self) -> None:
        """Initializer (logic handled in __new__ and _init_data)."""

    def _init_data(self) -> None:
        """Initializes the internal config state."""
        self._io_lock = threading.Lock()
        self._lock = threading.RLock()
        self.load_warning = ""
        self._load_failed = False
        self.config: AppConfig = AppConfig()
        self._base_config_data: dict[str, Any] = self.config.model_dump()
        self.load()

    @classmethod
    def create(cls) -> DataManager:
        """Creates a standalone DataManager instance (non-singleton).

        Useful for dependency injection, testing, and scenarios where
        a fresh configuration state is needed without affecting the
        global singleton.

        Returns:
            A new DataManager instance with its own configuration.
        """
        instance = super().__new__(cls)
        instance._init_data()
        return instance

    @classmethod
    def reset(cls) -> None:
        """Resets the global singleton instance.

        After calling this, the next call to ``DataManager()`` will
        create a fresh instance with default configuration.
        """
        with cls._lock:
            cls._instance = None

    @classmethod
    @contextlib.contextmanager
    def activate(
        cls, instance: DataManager | None = None
    ) -> Generator[DataManager, None, None]:
        """Temporarily sets a DataManager instance as the active singleton.

        Args:
            instance: The instance to activate. If None, a fresh standalone
                      instance is created.

        Yields:
            The active DataManager instance.

        Example::

            dm = DataManager.create()
            dm.config.last_directory = "/tmp"
            with DataManager.activate(dm):
                # All code using DataManager() will get 'dm'
                assert DataManager().config.last_directory == "/tmp"
        """
        with cls._lock:
            old = cls._instance
            cls._instance = instance if instance is not None else cls.create()
        try:
            yield cls._instance
        finally:
            with cls._lock:
                cls._instance = old

    @property
    def data(self) -> dict[str, Any]:
        """Provides a dictionary view of the config for legacy compatibility.

        DEPRECATED: Use direct access to self.config where possible.
        """
        return self.config.model_dump()

    def load(self) -> None:
        """Loads configuration from disk with validation and normalization.

        Ensures all keys are properly normalized according to the current
        platform's rules. Legacy keys are migrated on-the-fly.
        """
        with self._io_lock:
            config_file = _get_config_file()
            if not config_file.exists():
                return

            try:
                with open(config_file, encoding="utf-8") as f:
                    raw_data = json.load(f)

                # Migrate and normalize project keys
                if isinstance(raw_data, dict) and isinstance(raw_data.get("projects"), dict):
                    normalized_projects = {}
                    for k, v in raw_data["projects"].items():
                        try:
                            norm_k = PathValidator.norm_path(k)
                            if norm_k:
                                normalized_projects[norm_k] = v
                        except Exception:
                            logger.exception(f"Failed to normalize project key '{k}'")
                    raw_data["projects"] = normalized_projects

                # Validate against schema
                try:
                    loaded = AppConfig.model_validate(raw_data)
                    self.load_warning = ""
                except ValidationError:
                    loaded = _recover_config(raw_data)
                    self.load_warning = (
                        "Invalid configuration entries were skipped. Check the log; "
                        "the original will be backed up before saving."
                    )

                # Ensure list normalization
                loaded.recent_projects = [
                    p
                    for p in [
                        PathValidator.norm_path(x)
                        for x in loaded.recent_projects
                    ]
                    if p
                ]
                loaded.pinned_projects = [
                    p
                    for p in [
                        PathValidator.norm_path(x)
                        for x in loaded.pinned_projects
                    ]
                    if p
                ]
                with self._lock:
                    self.config = loaded
                    self._base_config_data = loaded.model_dump()
                    self._load_failed = False

            except Exception:
                self._load_failed = True
                self.load_warning = (
                    "Cannot load config.json. Saving disabled until repaired and reloaded."
                )
                logger.exception("Failed to load or validate configuration")

    def save(self) -> None:
        """Serialize writers without holding the state lock during disk I/O."""
        with self._io_lock:
            if self._load_failed:
                raise ValueError(self.load_warning)
            self._save_snapshot()

    def _save_snapshot(self) -> None:
        with self._lock:
            snapshot = self.config.model_dump()
        config_file = _get_config_file()
        temp_path: str | None = None
        try:
            config_file.parent.mkdir(parents=True, exist_ok=True)
            with _config_file_lock(config_file):
                disk_data: dict[str, Any] = self._base_config_data
                if config_file.exists():
                    try:
                        with open(config_file, encoding="utf-8") as f:
                            disk_data = AppConfig.model_validate(json.load(f)).model_dump()
                    except ValueError:
                        # A corrupt or out-of-range on-disk config must not
                        # brick every later save: treat it as "no external
                        # edits" and rewrite the file from local state.
                        # Preserve the corrupt file first so the user's
                        # data can still be recovered manually.
                        try:
                            stamp = time.strftime("%Y%m%d-%H%M%S")
                            suffix = f"{stamp}-{uuid.uuid4().hex}"
                            backup_name = f"{config_file.name}.corrupt-{suffix}"
                            shutil.copy2(config_file, config_file.parent / backup_name)
                            logger.exception(
                                "Disk configuration is invalid; backed it up "
                                "to %s and rewriting it with the current "
                                "in-memory state.",
                                backup_name,
                            )
                        except Exception:
                            logger.exception(
                                "Disk configuration is invalid and could not "
                                "be backed up; refusing to overwrite it."
                            )
                            raise

                merged_data = _merge_config_values(self._base_config_data, snapshot, disk_data)
                validated_app = AppConfig.model_validate(merged_data)
                data_json = validated_app.model_dump_json(indent=4)

                with tempfile.NamedTemporaryFile(
                    "w",
                    encoding="utf-8",
                    suffix=".json.tmp",
                    dir=str(config_file.parent),
                    delete=False,
                ) as f:
                    temp_path = f.name
                    f.write(data_json)

                for attempt in range(MAX_SAVE_RETRIES):
                    try:
                        os.replace(temp_path, config_file)
                        temp_path = None
                        break
                    except PermissionError:
                        if attempt == MAX_SAVE_RETRIES - 1:
                            raise
                        time.sleep(0.05 * (attempt + 1))
                # Preserve live references held by the desktop UI
                # while reflecting merged changes, and align base snapshot with disk state.
                with self._lock:
                    current = self.config.model_dump()
                    if current != snapshot:
                        # Keep edits made while the file lock was busy.
                        validated_app = AppConfig.model_validate(
                            _merge_config_values(snapshot, current, merged_data)
                        )
                    _update_in_place(self.config, validated_app)
                    self._base_config_data = copy.deepcopy(merged_data)

        except Exception:
            if temp_path and os.path.exists(temp_path):
                with contextlib.suppress(Exception):
                    os.unlink(temp_path)
            logger.exception("Failed to save configuration")
            raise

    def add_to_recent(self, path: str) -> None:
        """Adds a project path to the recent list, maintaining a cap.

        Args:
            path: The project root directory path.
        """
        with self._lock:
            norm_p = PathValidator.norm_path(path)
            if not norm_p:
                return

            if norm_p in self.config.recent_projects:
                self.config.recent_projects.remove(norm_p)

            self.config.recent_projects.insert(0, norm_p)
            self.config.recent_projects = self.config.recent_projects[:15]
            self.config.last_directory = norm_p
        self.save()

    def toggle_pinned(self, path: str) -> bool:
        """Toggles the pinned status of a workspace.

        Args:
            path: The project path to toggle.

        Returns:
            The new pinned status (True if pinned).
        """
        with self._lock:
            norm_p = PathValidator.norm_path(path)
            if not norm_p:
                return False

            if norm_p in self.config.pinned_projects:
                self.config.pinned_projects.remove(norm_p)
                status = False
            else:
                self.config.pinned_projects.append(norm_p)
                status = True
        self.save()
        return status

    def get_workspaces_summary(self) -> dict[str, list[dict[str, str]]]:
        """Returns a summarized view of pinned and recent workspaces."""
        with self._lock:
            pinned = self.config.pinned_projects.copy()
            recent = self.config.recent_projects.copy()
        return {
            "pinned": [
                {"path": p, "name": pathlib.Path(p).name}
                for p in pinned if os.path.exists(p)
            ],
            "recent": [
                {"path": p, "name": pathlib.Path(p).name}
                for p in recent if p not in pinned and os.path.exists(p)
            ],
        }

    def get_project_data_obj(self, path_str: str) -> ProjectConfig:
        """Retrieves the ProjectConfig object for a path, creating if needed.

        Args:
            path_str: The project root path.

        Returns:
            The ProjectConfig instance.

        Raises:
            ValueError: If the normalized path is empty.
        """
        with self._lock:
            norm_p = PathValidator.norm_path(path_str)
            if not norm_p:
                # Refuse to create a "" key: it would poison the projects
                # map and later resolve_project_root() checks.
                raise ValueError("Project path must not be empty.")
            if norm_p not in self.config.projects:
                self.config.projects[norm_p] = ProjectConfig()
            return self.config.projects[norm_p]

    def get_project_data(self, path_str: str) -> dict[str, Any]:
        """Legacy compatibility wrapper for get_project_data_obj."""
        return self.get_project_data_obj(path_str).model_dump()

    def batch_stage(self, project_path: str, paths: list[str]) -> int:
        """Adds multiple paths to a project's staging list.

        Args:
            project_path: The root path of the project.
            paths: List of file paths to stage.

        Returns:
            The number of new items actually added.
        """
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            added_count = 0
            staged = set(proj.staging_list)
            for raw_p in paths:
                p = PathValidator.norm_path(raw_p)
                if p and p not in staged:
                    staged.add(p)
                    proj.staging_list.append(p)
                    added_count += 1
        if added_count > 0:
            self.save()
        return added_count

    def resolve_project_root(self, target_path_str: str) -> str | None:
        """Identifies which registered project a path belongs to.

        Args:
            target_path_str: The path to check.

        Returns:
            The normalized project root path, or None if not found.
        """
        if not target_path_str:
            return None
        with self._lock:
            roots = list(self.config.projects)
        for root in sorted(roots, key=len, reverse=True):
            if PathValidator.is_safe(target_path_str, root):
                with self._lock:
                    if root in self.config.projects:
                        return root
        return None

    def add_note(self, project_path: str, file_path: str, note: str) -> None:
        """Stores a note for a specific file."""
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            norm_f = PathValidator.norm_path(file_path)
            if norm_f:
                proj.notes[norm_f] = note
        if norm_f:
            self.save()

    def add_tag(self, project_path: str, file_path: str, tag: str) -> None:
        """Adds a tag to a file."""
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            norm_f = PathValidator.norm_path(file_path)
            if norm_f:
                if norm_f not in proj.tags:
                    proj.tags[norm_f] = []
                if tag not in proj.tags[norm_f]:
                    proj.tags[norm_f].append(tag)
                else:
                    return
        if norm_f:
            self.save()

    def remove_tag(self, project_path: str, file_path: str, tag: str) -> None:
        """Removes a tag from a file."""
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            norm_f = PathValidator.norm_path(file_path)
            if norm_f in proj.tags and tag in proj.tags[norm_f]:
                proj.tags[norm_f].remove(tag)
            else:
                return
        self.save()

    def save_session(self, project_path: str, session_data: dict[str, Any]) -> None:
        """Records a user session for a project."""
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            proj.sessions.insert(0, session_data)
            proj.sessions = proj.sessions[:5]
        self.save()

    def update_project_settings(self, project_path: str, settings: dict[str, Any]) -> None:
        """Updates multiple project settings, enforcing whitelists.

        Args:
            project_path: The project root.
            settings: Dictionary of keys and values to update.
        """
        settings = settings.copy()
        if isinstance(settings.get("staging_list"), list):
            normalized = [
                p for p in (PathValidator.norm_path(x) for x in settings["staging_list"]) if p
            ]
            if not all(map(PathValidator.for_root(project_path), normalized)):
                raise ValueError("Staging paths must stay inside the project.")
            settings["staging_list"] = normalized
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            candidate = proj.model_dump()
            for k, v in settings.items():
                if k in self.MUTABLE_SETTINGS:
                    if k == "search_settings" and isinstance(v, dict):
                        candidate[k] = SearchSettings.model_validate(v).model_dump()
                    elif k == "custom_tools":
                        if not isinstance(v, dict) or not all(
                            isinstance(name, str) and isinstance(template, str)
                            for name, template in v.items()
                        ):
                            raise ValueError("Custom tools must map names to command templates.")
                        candidate[k] = v
                    elif k == "quick_categories":
                        if not isinstance(v, dict) or not all(
                            isinstance(name, str) and isinstance(path, str)
                            for name, path in v.items()
                        ):
                            raise ValueError("Categories must map names to relative paths.")
                        for rel_dir in v.values():
                            segments = rel_dir.replace("\\", "/").split("/")
                            if any(segment == ".." for segment in segments):
                                raise ValueError("Category paths cannot contain '..' traversal.")
                        candidate[k] = v
                    else:
                        candidate[k] = v
                else:
                    logger.warning(f"Blocked attempt to modify protected project key: {k}")
            proj = ProjectConfig.model_validate(candidate)
            # Write back through the same guard as every other mutation:
            # a direct norm_path() write would silently accept an empty key
            # if a caller ever bypasses the registration gate.
            norm_key = PathValidator.norm_path(project_path)
            if not norm_key:
                raise ValueError("Project path must not be empty.")
            if norm_key in self.config.projects:
                _update_in_place(self.config.projects[norm_key], proj)
            else:
                self.config.projects[norm_key] = proj
        self.save()

    def update_custom_tools(self, project_path: str, tools: dict[str, str]) -> None:
        """Updates the custom tools dictionary for a project."""
        if not isinstance(tools, dict):
            raise ValueError("tools must be a dictionary.")
        for name, template in tools.items():
            if not isinstance(name, str):
                raise ValueError(f"Tool name must be a string, got {type(name).__name__}.")
            if not isinstance(template, str):
                raise ValueError("Tool command template must be a string.")
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            proj.custom_tools = tools
        self.save()

    def update_quick_categories(self, project_path: str, categories: dict[str, str]) -> None:
        """Updates quick categories, ensuring no traversal in relative paths."""
        if not isinstance(categories, dict) or not all(
            isinstance(name, str) and isinstance(path, str)
            for name, path in categories.items()
        ):
            raise ValueError("Categories must map string names to string paths.")
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            for _name, rel_dir in categories.items():
                # Reject any ".." path segment (works for "a/../b", "..\\x",
                # and bare ".."). A naive substring check would also reject
                # legitimate names like "v2..0" or "my..dir".
                segments = rel_dir.replace("\\", "/").split("/")
                if any(seg == ".." for seg in segments):
                    raise ValueError(f"Category path '{rel_dir}' contains illegal '..' traversal.")
            proj.quick_categories = categories
        self.save()

    def add_to_group(self, project_path: str, group_name: str, file_paths: list[str]) -> None:
        """Adds files to a favorite group."""
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            if group_name not in proj.groups:
                proj.groups[group_name] = []
            members = set(proj.groups[group_name])
            for raw_p in file_paths:
                p = PathValidator.norm_path(raw_p)
                if p and p not in members:
                    members.add(p)
                    proj.groups[group_name].append(p)
        self.save()

    def remove_from_group(self, project_path: str, group_name: str, file_paths: list[str]) -> None:
        """Removes files from a favorite group."""
        with self._lock:
            proj = self.get_project_data_obj(project_path)
            if group_name in proj.groups:
                for raw_path in file_paths:
                    norm_p = PathValidator.norm_path(raw_path)
                    if norm_p in proj.groups[group_name]:
                        proj.groups[group_name].remove(norm_p)
            else:
                return
        self.save()

    def update_global_settings(self, settings: dict[str, Any]) -> None:
        """Updates global settings with validation."""
        with self._lock:
            current = self.config.global_settings.model_dump()
            current.update(settings)
            self.config.global_settings = GlobalSettings.model_validate(current)
        self.save()
