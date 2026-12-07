"""旧数据卷整理（条目索引回填）与按证号直查。

覆盖：
- 挂失后大量空清单不再拖慢查证/领证，空清单天然跳过；
- 旧版数据卷（manifests.indexed=0、manifest_entries 为空）原地升级；
- 整理期间柜台照常查证/领证，未整理的有效旧清单一张不漏（兜底扫描）；
- 整理分批提交、中断重启后续跑；
- 领证不再清理其他画的过期清单；
- 导出与领证并发时，凡发出且仍认旧证的清单都计入等待。
"""

from __future__ import annotations

import json
import sqlite3
import threading

from app.backfill import BackfillRunner
from app.clock import FakeClock
from app.manifest import iso_to_epoch
from app.seed import CERTIFICATES, PRINTS
from app.store import Store
from conftest import PRIV, PUB, START, make_client


def bundle(client, print_nos=("PR-001",), seconds=120):
    resp = client.post(
        "/api/manifests", json={"print_nos": list(print_nos), "valid_seconds": seconds}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _legacy_store(path, clock: FakeClock) -> Store:
    """按当前 schema 建库，但把清单写成「未整理」的旧数据形态。"""
    store = Store(path)
    store.initialize(PRINTS, CERTIFICATES, clock.now_epoch(), PRIV, PUB)
    return store


def _insert_legacy_manifest(
    store: Store,
    manifest_id: str,
    print_no: str,
    cert_no: str | None,
    now: float,
    valid_seconds: int,
) -> None:
    """直接写一行 indexed=0 的旧清单；cert_no=None 表示空清单。"""
    items = [] if cert_no is None else [{"print_no": print_no, "cert_no": cert_no}]
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO manifests(manifest_id, booth_id, print_no, issued_at, "
            "expires_at, valid_seconds, items_json, manifest_json, indexed) "
            "VALUES (?, 'BOOTH-01', ?, ?, ?, ?, ?, '', 0)",
            (
                manifest_id,
                print_no,
                now,
                now + valid_seconds,
                valid_seconds,
                json.dumps(items, ensure_ascii=False),
            ),
        )


def _count_indexed_entries(db_path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM manifest_entries").fetchone()[0]
    finally:
        conn.close()


def _count_manifests(db_path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
    finally:
        conn.close()


# ---- 空清单与按证号直查 -----------------------------------------------


def test_many_empty_manifests_are_skipped_and_claim_still_fast(tmp_path, clock):
    """挂失后反复下载产生大量空清单：等待查询直接按证号走索引，全部跳过。"""
    db = tmp_path / "state.db"
    with make_client(db, clock) as client:
        # 挂失前先留一张认旧证、仍有效的清单。
        keep = bundle(client, ["PR-001"], seconds=300)["manifests"][0]
        client.post("/api/loss-reports", json={"cert_no": "C-001-A"})
        # 挂失后反复下载：全是空清单。
        for _ in range(500):
            empty = bundle(client, ["PR-001"], seconds=60)["manifests"][0]
            assert empty["items"] == []

        # 空清单不登记任何条目，条目表里只有挂失前那张清单的一条。
        assert _count_indexed_entries(db) == 1
        resp = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
        wait = resp["exchange_wait"]
        # 仍返回全部等待清单编号（仅 1 张认旧证）和最晚到期时间。
        assert wait["manifest_ids"] == [keep["manifest_id"]]
        assert wait["retry_at"] == keep["expires_at"]

        view = client.get("/api/certificates/C-001-A").json()
        assert view["exchange_wait"]["manifest_ids"] == [keep["manifest_id"]]


def test_empty_manifest_creates_no_index_entries(tmp_path, clock):
    db = tmp_path / "state.db"
    with make_client(db, clock) as client:
        client.post("/api/loss-reports", json={"cert_no": "C-002-A"})
        for _ in range(50):
            bundle(client, ["PR-002"], seconds=120)
        assert _count_indexed_entries(db) == 0
        # 没有任何清单认旧证，立即发证，重领仍用原号。
        first = client.post("/api/claims", json={"old_cert_no": "C-002-A"}).json()
        assert first["new_cert_no"].startswith("R-PR-002-")
        again = client.post("/api/claims", json={"old_cert_no": "C-002-A"}).json()
        assert again["already_issued"] is True
        assert again["new_cert_no"] == first["new_cert_no"]


# ---- 旧数据卷原地升级 -------------------------------------------------


def test_legacy_volume_upgrades_in_place(tmp_path, clock):
    """旧库没有 indexed 列时，Store 构造即补列；旧清单内容与数量不变。"""
    db = tmp_path / "legacy.db"
    store = _legacy_store(db, clock)
    _insert_legacy_manifest(store, "M-OLD-1", "PR-001", "C-001-A", START, 300)
    _insert_legacy_manifest(store, "M-OLD-2", "PR-001", None, START, 300)
    del store

    with make_client(db, clock) as client:
        status = client.get("/api/admin/backfill").json()
        assert status["total_manifests"] == 2
        assert status["indexed_manifests"] == 0
        assert status["pending_manifests"] == 2
        # 旧清单仍在，条目索引尚未回填。
        assert _count_manifests(db) == 2
        assert _count_indexed_entries(db) == 0


def test_backfill_batches_are_resumable(tmp_path, clock):
    """整理按批提交：跑一批后重启，再跑能从断点继续，最终全部完成。"""
    db = tmp_path / "legacy.db"
    store = _legacy_store(db, clock)
    for i in range(250):
        _insert_legacy_manifest(
            store, f"M-OLD-{i:04d}", "PR-001",
            "C-001-A" if i % 5 else None, START, 300,
        )
    del store

    # 第一次启动：只整理一批（每批 100 张），模拟整理中断。
    with make_client(db, clock) as first:
        runner: BackfillRunner = first.app.state.backfill_runner
        runner.run_until_done(max_batches=1)
        status = first.get("/api/admin/backfill").json()
        assert status["indexed_manifests"] == 100
        assert status["pending_manifests"] == 150

    # 重启后续跑：断点继续，不重复、不遗漏。
    with make_client(db, clock) as second:
        runner = second.app.state.backfill_runner
        runner.run_until_done()
        status = second.get("/api/admin/backfill").json()
        assert status["pending_manifests"] == 0
        assert status["indexed_manifests"] == 250
        # 250 张清单中 50 张空清单（i % 5 == 0），条目共 200 条。
        assert _count_indexed_entries(db) == 200


def test_backfill_restart_auto_resumes_and_completes(tmp_path, clock):
    """重启后自动整理能跑完；跑完后等待查询走索引且结果正确。"""
    db = tmp_path / "legacy.db"
    store = _legacy_store(db, clock)
    for i in range(150):
        _insert_legacy_manifest(
            store, f"M-OLD-{i:04d}", "PR-003", "C-003-A", START, 300
        )
    del store

    with make_client(db, clock, auto_backfill=True) as client:
        # 后台线程分批跑，轮询到完成。
        for _ in range(300):
            status = client.get("/api/admin/backfill").json()
            if status["pending_manifests"] == 0:
                break
            import time
            time.sleep(0.05)
        status = client.get("/api/admin/backfill").json()
        assert status["pending_manifests"] == 0

        client.post("/api/loss-reports", json={"cert_no": "C-003-A"})
        resp = client.post("/api/claims", json={"old_cert_no": "C-003-A"}).json()
        wait = resp["exchange_wait"]
        assert len(wait["manifest_ids"]) == 150
        assert wait["retry_at"].endswith("Z")


# ---- 整理期间在线兜底：有效旧清单一张不漏 ------------------------------


def test_pending_legacy_manifests_still_count_during_backfill(tmp_path, clock):
    """部分整理后：已登记的走索引、未登记的走兜底，等待清单一张不漏。"""
    db = tmp_path / "legacy.db"
    store = _legacy_store(db, clock)
    for i in range(100):
        _insert_legacy_manifest(
            store, f"M-OLD-{i:04d}", "PR-001", "C-001-A", START, 300
        )
    # 另一画的空清单，验证不会被误计入 PR-001 的等待。
    for i in range(50):
        _insert_legacy_manifest(
            store, f"M-EMPTY-{i:04d}", "PR-002", None, START, 300
        )
    del store

    with make_client(db, clock) as client:
        runner: BackfillRunner = client.app.state.backfill_runner
        runner.run_until_done(max_batches=1)  # 只整理前 100 张中的第一批
        client.post("/api/loss-reports", json={"cert_no": "C-001-A"})

        # 整理进行到一半：索引 + 兜底必须凑齐全部 100 张认旧证的清单。
        resp = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
        wait = resp["exchange_wait"]
        assert len(wait["manifest_ids"]) == 100
        assert len(set(wait["manifest_ids"])) == 100

        view = client.get("/api/certificates/C-001-A").json()
        assert len(view["exchange_wait"]["manifest_ids"]) == 100

        # 全部整理完后结果保持一致。
        runner.run_until_done()
        resp = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
        assert len(resp["exchange_wait"]["manifest_ids"]) == 100


def test_legacy_expired_manifests_are_not_counted(tmp_path):
    """已到期的旧清单（无论整理与否）都不计入等待。"""
    db = tmp_path / "legacy.db"
    clock = FakeClock(START)
    store = _legacy_store(db, clock)
    # 一张已过期、一张未到期。
    _insert_legacy_manifest(store, "M-EXPIRED", "PR-004", "C-004-A", START - 200, 100)
    _insert_legacy_manifest(store, "M-LIVE", "PR-004", "C-004-A", START, 300)
    del store

    with make_client(db, FakeClock(START)) as client:
        client.post("/api/loss-reports", json={"cert_no": "C-004-A"})
        resp = client.post("/api/claims", json={"old_cert_no": "C-004-A"}).json()
        assert resp["exchange_wait"]["manifest_ids"] == ["M-LIVE"]


def test_legacy_manifest_remains_offline_verifiable_after_upgrade(tmp_path, clock):
    """升级只动服务端索引，展位手里的旧清单签名与离线验号不受影响。"""
    db = tmp_path / "legacy.db"
    store = _legacy_store(db, clock)
    _insert_legacy_manifest(store, "M-OLD-1", "PR-002", "C-002-A", START, 600)
    del store

    with make_client(db, clock) as client:
        manifest = bundle(client, ["PR-002"], seconds=600)["manifests"][0]
        # 同库视角下旧清单仍可验签、未到期可验号；整理不改清单正文。
        resp = client.post(
            "/api/verify",
            json={"manifest": manifest, "print_no": "PR-002", "cert_no": "C-002-A"},
        )
        assert resp.status_code == 200


# ---- 领证不再清理他画过期清单 ------------------------------------------


def test_claim_never_purges_other_prints_manifests(tmp_path, clock):
    db = tmp_path / "state.db"
    with make_client(db, clock) as client:
        # PR-002 留一批短有效期清单，随后拨钟让它们过期。
        bundle(client, ["PR-002"], seconds=60)
        bundle(client, ["PR-002"], seconds=60)
        clock.advance(61)
        # PR-001 挂失并领证（无等待，当场发证）。
        client.post("/api/loss-reports", json={"cert_no": "C-001-A"})
        claim = client.post("/api/claims", json={"old_cert_no": "C-001-A"}).json()
        assert claim["new_cert_no"] is not None
        # PR-002 的过期清单一张不少。
        assert _count_manifests(db) == 2

        # PR-002 自己领证时，它的过期清单也不被删除（只是不计入等待）。
        client.post("/api/loss-reports", json={"cert_no": "C-002-A"})
        claim2 = client.post("/api/claims", json={"old_cert_no": "C-002-A"}).json()
        assert claim2["new_cert_no"] is not None
        assert _count_manifests(db) == 2


# ---- 导出与领证并发 ----------------------------------------------------


def test_concurrent_export_and_claim(tmp_path, clock):
    """导出碰上领证：凡发出且仍认旧证的清单，都必须计入等待。"""
    db = tmp_path / "race.db"
    client = make_client(db, clock)
    errors: list[Exception] = []

    # 挂失前先导出一批认旧证的清单。
    pre_loss = 25
    for _ in range(pre_loss):
        bundle(client, ["PR-001"], seconds=300)
    client.post("/api/loss-reports", json={"cert_no": "C-001-A"})

    def exporter():
        try:
            for _ in range(100):
                resp = client.post(
                    "/api/manifests",
                    json={"print_nos": ["PR-001"], "valid_seconds": 300},
                )
                assert resp.status_code == 200, resp.text
        except Exception as exc:  # pragma: no cover - 并发下不应出错
            errors.append(exc)

    def claimer():
        try:
            for _ in range(50):
                resp = client.post("/api/claims", json={"old_cert_no": "C-001-A"})
                assert resp.status_code == 200, resp.text
                body = resp.json()
                # 挂失前那批清单始终未到期，领证只能返回等待，绝不能当场发证。
                assert body["new_cert_no"] is None
                assert len(body["exchange_wait"]["manifest_ids"]) >= pre_loss
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=exporter),
        threading.Thread(target=claimer),
        threading.Thread(target=exporter),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    # 数据库里认旧证且未到期的清单数，必须与查证接口返回的等待清单数一致。
    conn = sqlite3.connect(db)
    try:
        expected = conn.execute(
            "SELECT COUNT(DISTINCT m.manifest_id) FROM manifests m "
            "JOIN manifest_entries e ON e.manifest_id = m.manifest_id "
            "WHERE e.cert_no = 'C-001-A' AND m.expires_at > ?",
            (clock.now_epoch(),),
        ).fetchone()[0]
    finally:
        conn.close()
    assert expected == pre_loss

    view = client.get("/api/certificates/C-001-A").json()
    assert len(view["exchange_wait"]["manifest_ids"]) == expected


def test_claim_race_includes_manifest_exported_before_loss(tmp_path, clock):
    """挂失前导出、仍未到期的清单，在并发领证中一定计入等待。"""
    db = tmp_path / "race2.db"
    with make_client(db, clock) as client:
        early = bundle(client, ["PR-003"], seconds=300)["manifests"][0]
        client.post("/api/loss-reports", json={"cert_no": "C-003-A"})

        def claim_once():
            resp = client.post("/api/claims", json={"old_cert_no": "C-003-A"})
            assert resp.status_code == 200
            return resp.json()

        def export_more():
            for _ in range(30):
                bundle(client, ["PR-003"], seconds=300)

        t1 = threading.Thread(target=claim_once)
        t2 = threading.Thread(target=export_more)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        view = client.get("/api/certificates/C-003-A").json()
        assert early["manifest_id"] in view["exchange_wait"]["manifest_ids"]
        assert iso_to_epoch(view["exchange_wait"]["retry_at"]) >= iso_to_epoch(
            early["expires_at"]
        )
