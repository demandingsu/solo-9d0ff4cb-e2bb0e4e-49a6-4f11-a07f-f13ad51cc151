"""演示辅助接口：时间跳转。

默认关闭（EXCHANGE_DEMO_CLOCK=0）。docker-compose 中默认开启，便于在 /docs
演示完整时间线：清单未到期时领证被拦 → 把时钟拨过到期时刻 → 当场领证。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from .clock import DemoClock
from .errors import ApiError
from .models import ClockAdvanceRequest, ClockState

router = APIRouter(
    prefix="/api/admin",
    tags=["演示辅助"],
    responses={404: {"description": "演示时钟未启用"}},
)


def _demo_clock(request: Request) -> DemoClock:
    clock = request.app.state.demo_clock
    if clock is None:
        raise ApiError(404, "demo_clock_disabled", "演示时钟未启用")
    return clock


@router.get("/clock", response_model=ClockState, summary="查看演示时钟当前时刻")
def get_clock(request: Request):
    return {"epoch": _demo_clock(request).now_epoch()}


@router.post("/clock/advance", response_model=ClockState,
             summary="把演示时钟向前拨动若干秒，用于演示到期后领证")
def advance_clock(body: ClockAdvanceRequest, request: Request):
    return {"epoch": _demo_clock(request).advance(body.seconds)}
