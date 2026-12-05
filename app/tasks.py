import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from database import get_run_by_id, set_run_output_version
from services import kaggle_outputs
from services.redis_client import distributed_lock
from services.session_monitor import SessionMonitor

from app.celery_app import celery_app


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


@celery_app.task(name="app.tasks.monitor_active_sessions")
def monitor_active_sessions() -> dict[str, Any]:
    with distributed_lock(
        "beat:monitor_active_sessions", ttl_seconds=25, blocking=False
    ) as acquired:
        if not acquired:
            return {"skipped": "already_running"}
        _run_async(SessionMonitor.check_active_sessions(reap_cancelling=False))
        return {"success": True}


@celery_app.task(name="app.tasks.reap_cancelling_runs")
def reap_cancelling_runs() -> dict[str, Any]:
    with distributed_lock(
        "beat:reap_cancelling_runs", ttl_seconds=110, blocking=False
    ) as acquired:
        if not acquired:
            return {"skipped": "already_running"}
        _run_async(SessionMonitor.reap_stale_cancelling_runs())
        return {"success": True}


@celery_app.task(name="app.tasks.pull_outputs_task")
def pull_outputs_task(run_id: str) -> dict[str, Any]:
    run = get_run_by_id(run_id)
    if not run:
        return {"success": False, "run_id": run_id, "error": "Run not found"}

    probe = run.get("status") in ("stopped", "cancelling") and not run.get(
        "output_version"
    )
    target_dir, used_version, diagnostics = _run_async(
        kaggle_outputs.download_latest_outputs(
            run["account_username"],
            run["kernel_ref"],
            run_id,
            prefer_version=run.get("output_version"),
            probe_previous_for_stop=probe,
        )
    )
    if target_dir is None:
        hint = (" | ".join(diagnostics)) if diagnostics else "no diagnostics captured"
        raise RuntimeError(f"Kaggle output download failed: {hint}")

    if used_version and not run.get("output_version"):
        set_run_output_version(run_id, used_version)

    files = [
        {
            "name": f.name,
            "size": f.stat().st_size,
            "path": str(f.relative_to(target_dir)),
        }
        for f in target_dir.rglob("*")
        if f.is_file()
    ]
    return {
        "success": True,
        "run_id": run_id,
        "used_version": used_version,
        "file_count": len(files),
        "files": files,
    }
