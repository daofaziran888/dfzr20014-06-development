"""停留上限发布接口：线路按生效时间追加新版本，旧版本保留供在途运单复核。"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.route import RouteService
from app.services.transit import format_time, parse_time

router = APIRouter(prefix="/api/route", tags=["中转停留"])


class StayLimitPayload(BaseModel):
    minutes: int = Field(gt=0, le=1440)
    effective_at: str = Field(min_length=16, description="生效时间，格式 YYYY-MM-DD HH:MM")


@router.post("/{entry_id}/stay-limit")
def publish_stay_limit(entry_id: int, payload: StayLimitPayload) -> dict:
    """线路发布新的中转停留上限；既有约定允许普通货在途时更新，已发生停留仍按到达时版本判定。"""
    effective = parse_time(payload.effective_at)
    if effective is None:
        raise HTTPException(422, "生效时间格式应为 YYYY-MM-DD HH:MM")
    entry = RouteService().publish_stay_limit(entry_id, payload.minutes, effective)
    if entry is None:
        raise HTTPException(404, f"固定线路 {entry_id} 不存在")
    return {
        "ok": True,
        "message": f"线路 {entry_id} 停留上限已更新为 {payload.minutes} 分钟",
        "effective_at": format_time(effective),
        "versions": entry.get("停留上限版本"),
    }
