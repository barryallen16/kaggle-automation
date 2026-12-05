from celery.result import AsyncResult
from config import is_celery_enabled
from fastapi import APIRouter, HTTPException

from app.celery_app import celery_app

router = APIRouter(prefix="/api/tasks", tags=["Tasks"])


@router.get("/{task_id}")
async def get_task_status(task_id: str):
    if not is_celery_enabled():
        raise HTTPException(status_code=503, detail="Celery/Redis is not enabled")

    res = AsyncResult(task_id, app=celery_app)
    is_success = res.successful()
    is_failure = res.failed()
    return {
        "success": True,
        "task_id": task_id,
        "state": res.state,
        "ready": res.ready(),
        "result": res.result if is_success else None,
        "error": str(res.result) if is_failure else None,
    }
