"""可替换的时钟，便于测试有效期边界。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Protocol


def to_iso(epoch: float) -> str:
    """Unix 秒 → 带毫秒的 UTC ISO-8601 字符串（Z 结尾）。"""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Clock(Protocol):
    def now_epoch(self) -> float: ...


class SystemClock:
    def now_epoch(self) -> float:
        return time.time()


class FakeClock:
    """仅用于测试与演示。"""

    def __init__(self, epoch: float = 1_800_000_000.0) -> None:
        self._epoch = float(epoch)

    def now_epoch(self) -> float:
        return self._epoch

    def advance(self, seconds: float) -> float:
        self._epoch += float(seconds)
        return self._epoch



class DemoClock:
    """真实时间 + 可调偏移；供 /docs 演示清单到期后领证。"""

    def __init__(self, offset: float = 0.0) -> None:
        self._offset = float(offset)

    def now_epoch(self) -> float:
        return time.time() + self._offset

    def advance(self, seconds: float) -> float:
        self._offset += float(seconds)
        return self.now_epoch()
