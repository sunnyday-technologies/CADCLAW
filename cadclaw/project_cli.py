"""Shared project loading and bounded worker supervision for local commands."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time

from .project import read_json_project


def load_project(path):
    if Path(path).suffix.lower() in {".usd", ".usda", ".usdc"}:
        from .usd_project import read_project
        return read_project(path)
    return read_json_project(path)


def _supervise(command, log, *, timeout=360):
    # Reuse the qualified Phase2B ownership and cleanup boundary. CLI paths remain
    # relative to the caller's cwd; only our child/session may be stopped.
    from .geometry_query_jobs import _defer_launch_interrupt, _stop_worker, _process_options
    process=None;started=time.monotonic();status="failed";code=None;error=None;cleanup=True
    try:
        options=_process_options();options.update(cwd=str(Path.cwd()),stdout=log,stderr=subprocess.STDOUT,
            env=dict(os.environ,PYTHONDONTWRITEBYTECODE="1"))
        with _defer_launch_interrupt() as pending:
            process=subprocess.Popen(command,**options)
        if pending[0]:raise KeyboardInterrupt
        code=process.wait(timeout=max(.001,timeout-(time.monotonic()-started)))
        status="completed" if code==0 else "failed"
        if time.monotonic()-started > timeout:status="timed_out"
    except subprocess.TimeoutExpired:status="timed_out"
    except KeyboardInterrupt:status="cancelled"
    except OSError:error="worker_launch_or_wait_failed"
    finally:
        if process is not None:
            try:cleanup=_stop_worker(process)
            except (Exception, KeyboardInterrupt):cleanup=False
    if not cleanup:status="cleanup_failed"
    return {"status":status,"exit_code":code,"cleanup_complete":cleanup,"error_code":error,
            "elapsed_seconds":time.monotonic()-started}
