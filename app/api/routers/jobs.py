import json

from fastapi import APIRouter, Depends

from ...core.errors import ServiceError
from ...services import jobs
from ..deps import current_user

router = APIRouter()


@router.get("/api/jobs/{job_id}")
async def job_status(job_id: str, user=Depends(current_user)):
    data = await jobs.job_state(job_id)
    if not data:
        raise ServiceError("任务不存在", 404)
    payload = json.loads(data.get("payload") or "{}")
    if payload.get("user_id") != str(user.id):
        raise ServiceError("任务不存在", 404)
    result_raw = data.get("result")
    return {
        "job_id": job_id,
        "state": data.get("state"),
        "message": data.get("message"),
        "result": json.loads(result_raw) if result_raw else None,
    }
