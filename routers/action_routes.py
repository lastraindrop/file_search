"""Action routes — staging, categorization, tools, context, settings."""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from file_cortex_core import (
    ActionBridge,
    ContextFormatter,
    DataManager,
    FileOps,
    FileUtils,
    FormatUtils,
    PathValidator,
    logger,
)
from file_cortex_core.file_io import ScanLimitError
from file_cortex_core.process_utils import stop_child as _stop_registered_process
from routers.common import process_manager, register_process
from routers.schemas import (
    CategorizeRequest,
    GenerateRequest,
    GlobalSettingsRequest,
    ProcessTerminateRequest,
    StageAllRequest,
    StatsRequest,
    ToolExecuteRequest,
)
from routers.services import (
    get_dm,
    get_project_config_for_path,
    get_valid_project_root,
)

action_router = APIRouter()
_dm_dep = Depends(get_dm)


async def _run_scan(request: Request, work: Callable[[threading.Event], Any]) -> Any:
    """Signal the synchronous worker on disconnect and on task cancellation."""
    stop = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(work, stop))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.2)
            if not task.done() and await request.is_disconnected():
                raise HTTPException(status_code=499, detail="Client disconnected")
        return task.result()
    except ScanLimitError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    finally:
        stop.set()
        task.cancel()


def _validate_selection(paths: list[str], root: str, stop: threading.Event) -> None:
    safe = PathValidator.for_root(root)
    for path in paths:
        if stop.is_set():
            raise InterruptedError("Scan cancelled")
        if not safe(path):
            raise HTTPException(status_code=403, detail="All paths must stay inside the project")


@action_router.post("/api/generate")
async def generate_context(
    req: GenerateRequest, request: Request, dm: DataManager = _dm_dep
) -> dict[str, Any]:
    """Generates formatted context for files.

    The export can read up to 500 files / 50MB: run it on a worker thread so
    a large request cannot occupy the event loop or a threadpool slot for its
    whole duration (matching the MCP tools' ``asyncio.to_thread`` policy).
    """
    noise_reducer = (
        dm.config.global_settings.enable_noise_reducer
        if req.apply_noise_reducer is None
        else req.apply_noise_reducer
    )
    if not req.project_path:
        raise HTTPException(status_code=403, detail="A registered project path is required")

    root, proj_config = get_project_config_for_path(req.project_path, dm)
    if not root:
        raise HTTPException(status_code=403, detail="Access denied (Project path not registered)")

    prompt_prefix = None
    if proj_config and req.template_name:
        prompt_prefix = proj_config.get("prompt_templates", {}).get(req.template_name)

    # Apply the project's exclude patterns when expanding directories, the
    # same way /api/project/stats and the desktop export do: otherwise the
    # export can include files (__pycache__, node_modules...) that the token
    # estimate filtered out.
    manual_excludes = [
        e.strip()
        for e in (proj_config or {}).get("excludes", "").split()
        if e.strip()
    ]

    def _build(stop: threading.Event) -> str:
        _validate_selection(req.files, root, stop)
        if req.export_format == "xml":
            return ContextFormatter.to_xml(
                req.files,
                root_dir=root,
                prompt_prefix=prompt_prefix,
                manual_excludes=manual_excludes,
                include_blueprint=req.include_blueprint,
                stop_event=stop,
                apply_noise_reducer=noise_reducer,
            )
        return ContextFormatter.to_markdown(
            req.files,
            stop_event=stop,
            root_dir=root,
            prompt_prefix=prompt_prefix,
            manual_excludes=manual_excludes,
            apply_noise_reducer=noise_reducer,
        )

    content = await _run_scan(request, _build)
    return {
        "content": content,
        "tokens": await asyncio.to_thread(FormatUtils.estimate_tokens, content),
    }


@action_router.post("/api/project/stats")
async def get_staging_stats(
    req: StatsRequest, request: Request, dm: DataManager = _dm_dep
) -> dict[str, int]:
    """Gets aggregate token stats for selected files.

    Reads up to 1MB per file for token estimation: run it off the event loop
    (see generate_context).
    """
    if not req.project_path:
        raise HTTPException(status_code=403, detail="A registered project path is required")
    root = get_valid_project_root(req.project_path, dm)
    if not root:
        raise HTTPException(status_code=403, detail="Access denied")

    proj_data = dm.get_project_data(root)
    ex_str = proj_data.get("excludes", "")
    manual_excludes = [e.strip() for e in ex_str.split() if e.strip()]

    def _compute(stop: threading.Event) -> dict[str, int]:
        _validate_selection(req.paths, root, stop)
        all_files = FileUtils.flatten_paths(req.paths, root, manual_excludes, True, stop)
        total_tokens = 0
        for f_str in all_files:
            if stop.is_set():
                break
            p = pathlib.Path(f_str)
            if p.is_file() and p.exists() and not FileUtils.is_binary(p):
                try:
                    total_tokens += FormatUtils.estimate_tokens(
                        FileUtils.read_text_smart(p, max_bytes=1024 * 1024)
                    )
                except Exception as e:
                    logger.debug(f"Stats calculation failed for {f_str}: {e}")
        return {"total_tokens": total_tokens, "file_count": len(all_files)}

    return await _run_scan(request, _compute)


@action_router.get("/api/global/settings")
def get_global_settings(dm: DataManager = _dm_dep) -> dict[str, Any]:
    """Gets global settings."""
    return dm.config.global_settings.model_dump()


@action_router.post("/api/global/settings")
def update_global_settings(
    req: GlobalSettingsRequest, dm: DataManager = _dm_dep
) -> dict[str, str]:
    """Updates global settings."""
    data = req.model_dump(exclude_unset=True)
    if "settings" in data and isinstance(data["settings"], dict):
        data.update(data.pop("settings"))
    # Explicit nulls on optional fields mean "leave unchanged" (the frontend
    # serializes empty inputs as null); dropping them keeps GlobalSettings
    # validation strict for real values instead of failing with a 500.
    data = {k: v for k, v in data.items() if v is not None}

    dm.update_global_settings(data)
    return {"status": "ok"}


@action_router.post("/api/actions/stage_all")
async def api_stage_all(
    req: StageAllRequest, request: Request, dm: DataManager = _dm_dep
) -> dict[str, Any]:
    """Stages all files in a project."""
    root, proj_config = get_project_config_for_path(req.project_path, dm)
    if not root or proj_config is None:
        raise HTTPException(status_code=403, detail="Project not registered")

    manual_excludes = (
        proj_config.get("excludes", "").split() if req.apply_excludes else []
    )

    try:
        items = await _run_scan(
            request, lambda stop: FileUtils.get_project_items(
                root, manual_excludes, use_gitignore=True, mode=req.mode, stop_event=stop
            )
        )
        added = await asyncio.to_thread(dm.batch_stage, root, items)
        return {"status": "ok", "added_count": added}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Stage All failed")
        raise HTTPException(status_code=500, detail=str(e)) from e


@action_router.post("/api/actions/categorize")
def api_categorize(
    req: CategorizeRequest, dm: DataManager = _dm_dep
) -> dict[str, Any]:
    """Categorizes files into a directory."""
    try:
        project_root = get_valid_project_root(req.project_path, dm)
        if not project_root:
            raise HTTPException(status_code=403, detail="Access denied")

        # BUG-W2 fix: validate every source path is within project root.
        # Matches the pattern used by api_execute_tool (line 204) and api_delete.
        safe = PathValidator.for_root(project_root)
        for p in req.paths:
            if not safe(p):
                logger.warning(f"AUDIT - categorize rejected unsafe path: {p}")
                raise HTTPException(
                    status_code=403, detail=f"Path outside project boundary: {p}"
                )

        logger.info(
            f"AUDIT - Batch categorizing {len(req.paths)} items "
            f"to '{req.category_name}'"
        )
        failures: list[dict[str, str]] = []
        moved = FileOps.batch_categorize(
            project_root, req.paths, req.category_name, failures=failures
        )
        return {
            "status": "ok",
            "moved_count": len(moved),
            "paths": moved,
            "failed_paths": [failure["path"] for failure in failures],
            "failures": failures,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@action_router.post("/api/actions/execute")
def api_execute_tool(
    req: ToolExecuteRequest, dm: DataManager = _dm_dep
) -> dict[str, Any]:
    """Executes a custom tool on files."""
    try:
        project_root = get_valid_project_root(req.project_path, dm)
        if not project_root:
            raise HTTPException(status_code=403, detail="Access denied")

        # Look up the config by the RESOLVED root, not the raw client path:
        # get_project_data() registers unknown keys on first sight, so a
        # subdirectory input would otherwise create a phantom project entry.
        proj_config = dm.get_project_data(project_root)
        template = proj_config.get("custom_tools", {}).get(req.tool_name)
        if not template:
            raise HTTPException(status_code=404, detail="Tool template not found")

        results = []
        # Parse once, defensively: a malformed FCTX_EXEC_TIMEOUT would
        # otherwise raise ValueError per path and surface as a misleading
        # "Execution failed to start".
        try:
            exec_timeout = int(os.getenv("FCTX_EXEC_TIMEOUT", "300"))
        except ValueError:
            logger.warning(
                "Invalid FCTX_EXEC_TIMEOUT value; falling back to 300s."
            )
            exec_timeout = 300
        for p in req.paths:
            if not PathValidator.is_safe(p, project_root):
                # Surface skipped paths instead of silently dropping them
                # (WS/CLI/MCP report skips; HTTP previously did not).
                results.append(
                    {"path": p, "error": "Path outside project root; skipped"}
                )
                continue

            try:
                proc = ActionBridge.create_process(template, p, project_root)
                if not register_process(proc.pid, proc):
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
                    results.append({"path": p, "error": "Too many active processes"})
                    continue

                try:
                    stdout, stderr = proc.communicate(timeout=exec_timeout)

                    results.append(
                        {
                            "path": p,
                            "stdout": stdout,
                            "stderr": stderr,
                            "exit_code": proc.returncode,
                            "pid": proc.pid,
                        }
                    )
                except subprocess.TimeoutExpired:
                    _stop_registered_process(proc)
                    proc.communicate(timeout=2)
                    results.append(
                        {
                            "path": p,
                            "error": (
                                f"Command timed out after {exec_timeout} seconds"
                            ),
                        }
                    )
                except Exception as e:
                    _stop_registered_process(proc)
                    results.append({"path": p, "error": f"Process error: {e}"})
                finally:
                    if proc.poll() is not None:
                        process_manager.unregister(proc.pid, proc)
            except Exception as e:
                results.append({"path": p, "error": f"Execution failed to start: {e}"})

        return {"status": "ok", "results": results}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@action_router.post("/api/actions/terminate")
def api_terminate_process(req: ProcessTerminateRequest) -> dict[str, Any]:
    """Terminates a running process."""
    proc = process_manager.get(req.pid)
    if not proc:
        return {
            "status": "error",
            "msg": "Process not found or already finished",
        }

    # BUG-W6 fix: verify the process is still the one we registered.
    if proc.pid != req.pid:
        logger.warning(
            f"AUDIT - PID mismatch on terminate: registered pid={proc.pid}, "
            f"requested pid={req.pid}"
        )
        return {"status": "error", "msg": "PID mismatch; possible PID reuse"}

    if proc.poll() is not None:
        process_manager.unregister(req.pid, proc)
        return {"status": "ok", "msg": "Process already finished"}

    logger.info(f"AUDIT - Terminating process {req.pid}")
    try:
        _stop_registered_process(proc)
    except Exception as e:
        logger.exception(f"Terminate failed for pid {req.pid}")
        if proc.poll() is None:
            return {"status": "error", "msg": str(e)}
    if proc.poll() is None:
        return {"status": "error", "msg": "Process is still running"}
    process_manager.unregister(req.pid, proc)
    return {"status": "ok"}
