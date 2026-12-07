"""旧清单条目的后台整理（回填 manifest_entries 索引）。

旧数据卷升级后，历史清单只带 items_json、没有条目索引。整理器在后台分批
把它们登记进 manifest_entries：

- 小批量提交，整理中断（进程退出/重启）后已完成的批次落库，重启自动续跑；
- 与普通请求共用 Store 的同一把锁，整理期间柜台照常查证、挂失与领证；
- 展位手里的旧清单不依赖服务端整理结果，离线验号完全不受影响；
- 读路径对「尚未整理完」的清单保留兜底扫描，仍有效的旧清单一张也不会漏。
"""

from __future__ import annotations

import threading

from .store import BACKFILL_BATCH_SIZE, Store


class BackfillRunner:
    def __init__(
        self,
        store: Store,
        batch_size: int = BACKFILL_BATCH_SIZE,
        batch_pause: float = 0.05,
    ) -> None:
        self.store = store
        self.batch_size = batch_size
        self.batch_pause = batch_pause
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        # running 表示后台线程是否应持续跑到整理完成；暂停只影响循环节奏。
        self._running = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.set()
        self._running = True
        thread = threading.Thread(
            target=self._loop, name="manifest-backfill", daemon=True
        )
        self._thread = thread
        thread.start()

    def pause(self) -> None:
        """请求后台整理暂停；已在执行中的批次会跑完，下一批不再启动。"""
        self._running = False
        self._wake.clear()

    def resume(self) -> None:
        """恢复（或触发一次）整理；已完成时不会再起线程。"""
        if self._thread is not None and self._thread.is_alive():
            self._running = True
            self._wake.set()
            return
        self.start()

    def stop(self) -> None:
        """应用关闭时停止后台线程。"""
        self._running = False
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=10)
        self._thread = None

    def run_until_done(self, max_batches: int | None = None) -> int:
        """同步整理：供测试与管理接口调用，返回实际处理的批次数。"""
        batches = 0
        while max_batches is None or batches < max_batches:
            done = self.store.backfill_batch(self.batch_size)
            if not done:
                break
            batches += 1
        return batches

    def _loop(self) -> None:
        while not self._stop.is_set():
            if not self._running:
                # 暂停态：等待 resume/stop 唤醒，不空转轮询数据库。
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue
            processed = self.store.backfill_batch(self.batch_size)
            if processed == 0:
                # 全部整理完毕：线程退出；之后若有旧库重新挂载，resume 可再起。
                self._running = False
                return
            # 批间让出写锁，避免长时间占住柜台请求。
            self._stop.wait(self.batch_pause)

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()
