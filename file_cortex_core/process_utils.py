"""Cross-platform process termination utilities for FileCortex."""

import logging
import os
import signal
import subprocess

logger = logging.getLogger(__name__)


def stop_child(proc: subprocess.Popen) -> None:
    """Stop an owned child, escalating only while its handle remains live."""
    if proc.poll() is not None:
        return
    group = os.name != "nt" and os.getpgid(proc.pid) == proc.pid
    if group:
        os.killpg(proc.pid, signal.SIGTERM)
    elif os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=5, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            if proc.poll() is None:
                proc.terminate()
    else:
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        if proc.poll() is None:
            if group:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            proc.wait(timeout=2)


def terminate_process(pid: int, expected: subprocess.Popen | None = None) -> bool:
    """Stop only the registered child; retain live handles for a later retry."""
    from routers.common import process_manager

    proc = process_manager.get(pid)
    if not pid or proc is None or proc.pid != pid:
        return False
    if expected is not None and proc is not expected:
        return False
    try:
        stop_child(proc)
    except Exception:
        logger.exception("Failed to stop child %d", pid)
    if proc.poll() is None:
        return False
    process_manager.unregister(pid, proc)
    return True
