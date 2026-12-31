"""Best-effort process-tree termination for local bridge subprocesses."""
from __future__ import annotations

import os
import signal
import subprocess


def terminate_process_tree(pid: int) -> None:
    """Terminate a process and its descendants without waiting indefinitely."""
    if not isinstance(pid, int) or pid <= 0:
        return

    if os.name == "nt":
        # taskkill /T handles descendants that would otherwise keep inherited
        # stdout/stderr handles open after the parent process is killed.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        return

    # POSIX callers must launch the child with start_new_session=True so its
    # PID is also the process-group ID.
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
