"""演示辅助接口：时间跳转与旧清单整理。

默认关闭（EXCHANGE_DEMO_CLOCK=0）。docker-compose 中默认开启，便于在 /docs
演示完整时间线：清单未到期时领证被拦 → 把时钟拨过到期时刻 → 当场领证；
以及制造大量旧清单后，手动驱动「整理中断 → 重启续跑」。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from .clock import DemoClock
from .errors import ApiError
from .models import (
    BackfillBatchRequest,
    BackfillStatus,
    ClockAdvanceRequest,
    ClockState,
)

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


def _backfill_status_body(request: Request) -> BackfillStatus:
    runner = request.app.state.backfill_runner
    status = request.app.state.store.backfill_status()
    return BackfillStatus(running=runner.is_running, **status)


@router.get("/clock", response_model=ClockState, summary="查看演示时钟当前时刻")
def get_clock(request: Request):
    return {"epoch": _demo_clock(request).now_epoch()}


@router.post("/clock/advance", response_model=ClockState,
             summary="把演示时钟向前拨动若干秒，用于演示到期后领证")
def advance_clock(body: ClockAdvanceRequest, request: Request):
    return {"epoch": _demo_clock(request).advance(body.seconds)}


@router.get(
    "/backfill",
    response_model=BackfillStatus,
    summary="查看旧清单条目索引的整理进度（生产环境也可查）",
)
def get_backfill(request: Request):
    return _backfill_status_body(request)


@router.post(
    "/backfill/run",
    response_model=BackfillStatus,
    summary="手动整理若干批旧清单（仅演示时钟开启时可用），用于演示中断与续跑",
)
def run_backfill(body: BackfillBatchRequest, request: Request):
    # 写操作只在演示环境开放；生产环境由后台线程自动完成整理。
    _demo_clock(request)
    runner = request.app.state.backfill_runner
    runner.run_until_done(max_batches=body.max_batches or None)
    return _backfill_status_body(request)


@router.post(
    "/backfill/pause",
    response_model=BackfillStatus,
    summary="暂停后台整理（仅演示时钟开启时可用）",
)
def pause_backfill(request: Request):
    _demo_clock(request)
    request.app.state.backfill_runner.pause()
    return _backfill_status_body(request)


@router.post(
    "/backfill/resume",
    response_model=BackfillStatus,
    summary="恢复后台整理（仅演示时钟开启时可用）",
)
def resume_backfill(request: Request):
    _demo_clock(request)
    request.app.state.backfill_runner.resume()
    return _backfill_status_body(request)
