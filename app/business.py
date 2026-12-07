"""业务规则：清单、离线验号、挂失与换证。"""

from __future__ import annotations

import json
import sqlite3
import uuid

from .clock import Clock, to_iso
from .errors import ApiError
from .manifest import build_manifest, contains, ensure_trusted, iso_to_epoch
from .models import (
    CertificateView,
    ClaimResponse,
    ExchangeSummary,
    ExchangeWaitInfo,
    LossReportResponse,
    LossReportSummary,
    SignedManifest,
)
from .store import Store


class ExchangeService:
    def __init__(
        self, store: Store, clock: Clock, private_key_hex: str, public_key_hex: str
    ) -> None:
        self.store = store
        self.clock = clock
        self.private_key = private_key_hex
        self.public_key = public_key_hex
        self.booth_id = store.get_setting("booth_id")

    def now(self) -> float:
        return self.clock.now_epoch()

    # ---- 画作与证 -------------------------------------------------------

    def list_prints(self) -> list[dict]:
        def read(conn: sqlite3.Connection):
            prints = conn.execute(
                "SELECT print_no, title, artist FROM prints ORDER BY print_no"
            ).fetchall()
            certs = conn.execute(
                "SELECT cert_no, print_no, status FROM certificates "
                "ORDER BY issued_at, cert_no"
            ).fetchall()
            return prints, certs

        prints, certs = self.store.read(read)
        by_print: dict[str, list[dict]] = {}
        for c in certs:
            by_print.setdefault(c["print_no"], []).append(
                {"cert_no": c["cert_no"], "status": c["status"]}
            )
        return [
            {
                "print_no": p["print_no"],
                "title": p["title"],
                "artist": p["artist"],
                "certificates": by_print.get(p["print_no"], []),
            }
            for p in prints
        ]

    # ---- 等待清单：按旧证号直查，未整理部分兜底 --------------------------

    def _pinning_manifests(
        self, conn: sqlite3.Connection, print_no: str, cert_no: str, now: float
    ) -> list[sqlite3.Row]:
        """返回仍未到期、且条目里仍含该证的全部清单。

        主路径走 manifest_entries 索引，按证号直接定位，不再逐份翻看清单正文；
        空清单没有条目，天然不会命中。对整理（回填）尚未覆盖的旧清单
        （indexed=0）再做一次兜底扫描，保证整理期间一张仍有效的旧清单都不漏。
        两路结果按 manifest_id 去重，并按到期时刻排序。
        """
        rows_by_id: dict[str, sqlite3.Row] = {}

        # 主路径：条目索引直查（只看未到期清单）。
        indexed = conn.execute(
            "SELECT m.* FROM manifest_entries e "
            "JOIN manifests m ON m.manifest_id = e.manifest_id "
            "WHERE e.cert_no = ? AND m.expires_at > ?",
            (cert_no, now),
        ).fetchall()
        for row in indexed:
            rows_by_id[row["manifest_id"]] = row

        # 兜底：后台整理尚未登记的旧清单（含大量空清单时也要逐条确认不漏）。
        pending = conn.execute(
            "SELECT * FROM manifests WHERE indexed = 0 AND print_no = ? "
            "AND expires_at > ?",
            (print_no, now),
        ).fetchall()
        for row in pending:
            if row["manifest_id"] in rows_by_id:
                continue
            if any(
                item.get("cert_no") == cert_no
                for item in json.loads(row["items_json"])
            ):
                rows_by_id[row["manifest_id"]] = row

        return sorted(rows_by_id.values(), key=lambda r: (r["expires_at"], r["id"]))

    @staticmethod
    def _wait_info(rows: list[sqlite3.Row], now: float) -> ExchangeWaitInfo:
        latest = max(row["expires_at"] for row in rows)
        return ExchangeWaitInfo(
            retry_at=to_iso(latest),
            wait_seconds=max(0, int(latest - now + 0.999)),
            manifest_ids=[row["manifest_id"] for row in rows],
        )

    def certificate_view(self, cert_no: str) -> CertificateView:
        """导出与挂失同时发生时，仍认旧证的清单有效期也计入换证等待时间。"""
        now = self.now()

        def read(conn: sqlite3.Connection):
            cert = conn.execute(
                "SELECT * FROM certificates WHERE cert_no = ?", (cert_no,)
            ).fetchone()
            if cert is None:
                return None
            loss = conn.execute(
                "SELECT * FROM loss_reports WHERE cert_no = ?", (cert_no,)
            ).fetchone()
            pinning = self._pinning_manifests(
                conn, cert["print_no"], cert["cert_no"], now
            )
            return cert, loss, pinning

        result = self.store.read(read)
        if result is None:
            raise ApiError(404, "cert_not_found", "证号不存在")
        cert, loss, pinning = result
        view = CertificateView(
            cert_no=cert["cert_no"],
            print_no=cert["print_no"],
            status=cert["status"],
            issued_at=to_iso(cert["issued_at"]),
            replaced_by=cert["replaced_by"],
        )
        if loss is not None:
            view.loss_report = LossReportSummary(
                loss_report_id=loss["id"],
                print_no=cert["print_no"],
                reported_at=to_iso(loss["reported_at"]),
            )
            if loss["exchange_cert_no"] is not None:
                view.exchange = ExchangeSummary(
                    new_cert_no=loss["exchange_cert_no"],
                    claimed_at=to_iso(loss["claimed_at"]),
                )
            elif pinning:
                view.exchange_wait = self._wait_info(pinning, now)
        return view

    # ---- 清单导出 -------------------------------------------------------

    def issue_manifests(
        self, print_nos: list[str], valid_seconds: int
    ) -> list[SignedManifest]:
        """按画号批量导出清单；与挂失共用同一把写锁，二者不会交错。

        先校验全部画号再写入，任何画号不存在都整批拒绝，不留下半批清单。
        新清单写入同时登记条目索引（indexed=1），柜台查证/领证可直接按证号定位。
        """
        now = self.now()
        issued: list[SignedManifest] = []
        with self.store.transaction() as conn:
            for print_no in print_nos:
                if conn.execute(
                    "SELECT 1 FROM prints WHERE print_no = ?", (print_no,)
                ).fetchone() is None:
                    raise ApiError(404, "print_not_found", f"画号不存在: {print_no}")
            for print_no in print_nos:
                # 只收录当前有效证；已挂失或已换发的旧证绝不会出现在新清单。
                certs = conn.execute(
                    "SELECT cert_no FROM certificates "
                    "WHERE print_no = ? AND status = 'active'",
                    (print_no,),
                ).fetchall()
                items = [(print_no, c["cert_no"]) for c in certs]
                manifest_id = f"M-{uuid.uuid4().hex}"
                signed = build_manifest(
                    private_key_hex=self.private_key,
                    public_key_hex=self.public_key,
                    manifest_id=manifest_id,
                    booth_id=self.booth_id,
                    print_no=print_no,
                    valid_seconds=valid_seconds,
                    issued_epoch=now,
                    items=items,
                )
                # 清单对外的到期时刻由 ISO 字符串决定；净值以它为准，
                # 避免毫秒截断导致验号与换证判断差几毫秒。
                issued_epoch = iso_to_epoch(signed.issued_at)
                expires_epoch = iso_to_epoch(signed.expires_at)
                conn.execute(
                    "INSERT INTO manifests(manifest_id, booth_id, print_no, issued_at, "
                    "expires_at, valid_seconds, items_json, manifest_json, indexed) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        manifest_id,
                        self.booth_id,
                        print_no,
                        issued_epoch,
                        expires_epoch,
                        valid_seconds,
                        json.dumps(
                            [{"print_no": p, "cert_no": c} for p, c in items],
                            ensure_ascii=False,
                        ),
                        signed.model_dump_json(),
                    ),
                )
                # 同步登记条目索引：空清单不产生条目，等待查询自然跳过它。
                conn.executemany(
                    "INSERT INTO manifest_entries(manifest_id, print_no, cert_no) "
                    "VALUES (?, ?, ?)",
                    [(manifest_id, print_no, c["cert_no"]) for c in certs],
                )
                issued.append(signed)
        return issued

    def issue_manifest(self, print_no: str, valid_seconds: int) -> SignedManifest:
        return self.issue_manifests([print_no], valid_seconds)[0]

    # ---- 本地验号 -------------------------------------------------------

    def verify(self, manifest: SignedManifest, print_no: str, cert_no: str) -> dict:
        """凭清单、画号、证号查验；清单到期即拒绝，不读取数据库当前状态。"""
        now = self.now()
        ensure_trusted(self.public_key, manifest, now)
        if not contains(manifest, print_no, cert_no):
            raise ApiError(403, "cert_not_in_manifest", "该画号/证号不在清单内")
        return {
            "valid": True,
            "mode": "offline",
            "manifest_id": manifest.manifest_id,
            "print_no": print_no,
            "cert_no": cert_no,
            "expires_at": manifest.expires_at,
            "checked_at": to_iso(now),
        }

    # ---- 挂失 -----------------------------------------------------------

    def report_loss(self, cert_no: str) -> LossReportResponse:
        now = self.now()
        with self.store.transaction() as conn:
            cert = conn.execute(
                "SELECT * FROM certificates WHERE cert_no = ?", (cert_no,)
            ).fetchone()
            if cert is None:
                raise ApiError(404, "cert_not_found", "证号不存在")
            existing = conn.execute(
                "SELECT * FROM loss_reports WHERE cert_no = ?", (cert_no,)
            ).fetchone()
            if existing is not None:
                # 重试挂失沿用原记录：不新建记录、不改挂失时间；换证后也照旧返回。
                return self._loss_response(existing, cert["print_no"], already=True)
            if cert["status"] != "active":
                raise ApiError(409, "cert_not_lostable", "该证当前不可挂失")
            conn.execute(
                "INSERT INTO loss_reports(cert_no, reported_at) VALUES (?, ?)",
                (cert_no, now),
            )
            # 挂失即吊销。已导出的旧清单仍认旧证——这正是换证等待时间的来源。
            conn.execute(
                "UPDATE certificates SET status = 'lost' WHERE cert_no = ?", (cert_no,)
            )
            row = conn.execute(
                "SELECT * FROM loss_reports WHERE cert_no = ?", (cert_no,)
            ).fetchone()
        return self._loss_response(row, cert["print_no"], already=False)

    @staticmethod
    def _loss_response(
        loss: sqlite3.Row, print_no: str, already: bool
    ) -> LossReportResponse:
        return LossReportResponse(
            loss_report_id=loss["id"],
            cert_no=loss["cert_no"],
            print_no=print_no,
            reported_at=to_iso(loss["reported_at"]),
            already_reported=already,
        )

    # ---- 换证 -----------------------------------------------------------

    def claim(self, old_cert_no: str) -> ClaimResponse:
        now = self.now()
        with self.store.transaction() as conn:
            cert = conn.execute(
                "SELECT * FROM certificates WHERE cert_no = ?", (old_cert_no,)
            ).fetchone()
            if cert is None:
                raise ApiError(404, "cert_not_found", "证号不存在")
            loss = conn.execute(
                "SELECT * FROM loss_reports WHERE cert_no = ?", (old_cert_no,)
            ).fetchone()
            if loss is None:
                raise ApiError(409, "loss_report_required", "请先挂失旧证")
            if loss["exchange_cert_no"] is not None:
                # 领过证再来领只返回已发出的证号，不再重新计算等待时间。
                return ClaimResponse(
                    old_cert_no=old_cert_no,
                    new_cert_no=loss["exchange_cert_no"],
                    claimed_at=to_iso(loss["claimed_at"]),
                    already_issued=True,
                )
            # 只按证号查「仍认旧证且未到期」的清单；不再删除任何清单，
            # 尤其不会顺带清掉其他画的过期清单。
            pinning = self._pinning_manifests(
                conn, cert["print_no"], cert["cert_no"], now
            )
            if pinning:
                # 还有清单认旧证：暂不发证，返回全部等待清单编号与最晚到期时间。
                return ClaimResponse(
                    old_cert_no=old_cert_no,
                    already_issued=False,
                    exchange_wait=self._wait_info(pinning, now),
                )
            new_no = f"R-{cert['print_no']}-{uuid.uuid4().hex[:8].upper()}"
            conn.execute(
                "INSERT INTO certificates(cert_no, print_no, status, issued_at) "
                "VALUES (?, ?, 'active', ?)",
                (new_no, cert["print_no"], now),
            )
            conn.execute(
                "UPDATE loss_reports SET exchange_cert_no = ?, claimed_at = ? WHERE id = ?",
                (new_no, now, loss["id"]),
            )
            conn.execute(
                "UPDATE certificates SET status = 'replaced', replaced_by = ? "
                "WHERE cert_no = ?",
                (new_no, old_cert_no),
            )
            return ClaimResponse(
                old_cert_no=old_cert_no,
                new_cert_no=new_no,
                claimed_at=to_iso(now),
                already_issued=False,
            )
