"""SQLite 状态存储。所有业务状态都保存在这里，进程重启后仍可恢复。"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .manifest import new_keypair

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prints (
    print_no TEXT PRIMARY KEY,
    title    TEXT NOT NULL,
    artist   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS certificates (
    cert_no     TEXT PRIMARY KEY,
    print_no    TEXT NOT NULL REFERENCES prints(print_no),
    status      TEXT NOT NULL CHECK (status IN ('active', 'lost', 'replaced')),
    issued_at   REAL NOT NULL,
    replaced_by TEXT UNIQUE
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_cert_per_print
    ON certificates(print_no) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS loss_reports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    cert_no          TEXT NOT NULL UNIQUE REFERENCES certificates(cert_no),
    reported_at      REAL NOT NULL,
    exchange_cert_no TEXT UNIQUE,
    claimed_at       REAL
);

CREATE TABLE IF NOT EXISTS manifests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id   TEXT NOT NULL UNIQUE,
    booth_id      TEXT NOT NULL,
    print_no      TEXT NOT NULL,
    issued_at     REAL NOT NULL,
    expires_at    REAL NOT NULL,
    valid_seconds INTEGER NOT NULL,
    items_json    TEXT NOT NULL,
    manifest_json TEXT NOT NULL
);

-- 按「旧证号」直接定位仍认它的清单，柜台查证/领证不再逐份翻 items_json。
-- 一条 (manifest, cert) 只登记一次；空清单不产生任何条目，天然被跳过。
CREATE TABLE IF NOT EXISTS manifest_entries (
    manifest_id TEXT NOT NULL REFERENCES manifests(manifest_id),
    print_no    TEXT NOT NULL,
    cert_no     TEXT NOT NULL,
    PRIMARY KEY (manifest_id, cert_no)
);

CREATE INDEX IF NOT EXISTS idx_manifest_entries_cert
    ON manifest_entries(cert_no);
"""

# 单批回填的清单条数：小批量提交，整理中断后最多重跑这一批。
BACKFILL_BATCH_SIZE = 100


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("请使用文件路径；内存库无法在进程重启后恢复")
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # executescript 自行提交，不能包在显式事务里。
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
            self._migrate_legacy_schema(conn)
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _migrate_legacy_schema(conn: sqlite3.Connection) -> None:
        """旧数据卷原地升级：为旧版 manifests 表补 indexed 标记列。

        已有数据行该列取 0（待回填）；新表由下方 ALTER 统一加上该列，
        之后业务写入一律显式置 1。升级只动 schema，不改动任何旧清单内容，
        旧清单签名与离线验号不受影响。
        """
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(manifests)")}
        if "indexed" not in cols:
            conn.execute("ALTER TABLE manifests ADD COLUMN indexed INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """串行化写事务；BEGIN IMMEDIATE 阻止清单导出与挂失交错。"""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                finally:
                    pass
                raise
            finally:
                conn.close()

    def read(self, fn):
        with self._lock:
            conn = self._connect()
            try:
                return fn(conn)
            finally:
                conn.close()

    # ---- 初始化 ---------------------------------------------------------

    def initialize(self, prints: list[dict], certificates: list[dict], epoch: float,
                   private_key_hex: str | None = None,
                   public_key_hex: str | None = None) -> tuple[str, str]:
        """首次启动写入预置数据；返回实际使用的 (私钥, 公钥)。"""
        with self.transaction() as conn:
            if conn.execute("SELECT COUNT(*) FROM prints").fetchone()[0] == 0:
                for item in prints:
                    conn.execute(
                        "INSERT INTO prints(print_no, title, artist) VALUES (?, ?, ?)",
                        (item["print_no"], item["title"], item["artist"]),
                    )
                for cert in certificates:
                    conn.execute(
                        "INSERT INTO certificates(cert_no, print_no, status, issued_at) "
                        "VALUES (?, ?, 'active', ?)",
                        (cert["cert_no"], cert["print_no"], epoch),
                    )
            self._ensure_setting(conn, "booth_id", "BOOTH-01")
            # 密钥落库：重启后旧清单仍能验签，不能每次启动换新密钥。
            if private_key_hex is None or public_key_hex is None:
                private_key_hex, public_key_hex = new_keypair()
            self._ensure_setting(conn, "signing_private_key", private_key_hex)
            self._ensure_setting(conn, "signing_public_key", public_key_hex)
        return (self.get_setting("signing_private_key"),
                self.get_setting("signing_public_key"))

    @staticmethod
    def _ensure_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO NOTHING",
            (key, value),
        )

    def get_setting(self, key: str) -> str:
        row = self.read(
            lambda conn: conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        )
        if row is None:
            raise KeyError(key)
        return str(row["value"])

    # ---- 旧清单整理（回填条目索引）--------------------------------------

    def backfill_batch(self, batch_size: int = BACKFILL_BATCH_SIZE) -> int:
        """把一批旧清单的条目登记进 manifest_entries，并标记为已整理。

        - 只处理 indexed=0 的旧清单；新清单写入时即登记并置 1，永远不会进到这里。
        - 整批在一个写事务内提交：进程中断后本批整体回滚，重启自动续跑。
        - ON CONFLICT DO NOTHING 保证重复回填也不会产生重复条目。
        - 返回本批处理的清单条数；返回 0 表示整理完成。
        """
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT manifest_id, print_no, items_json FROM manifests "
                "WHERE indexed = 0 ORDER BY id LIMIT ?",
                (batch_size,),
            ).fetchall()
            if not rows:
                return 0
            for row in rows:
                # 空清单没有条目可登记，只做 indexed 标记，读路径自然跳过它。
                entries = _extract_entries(row["items_json"])
                conn.executemany(
                    "INSERT INTO manifest_entries(manifest_id, print_no, cert_no) "
                    "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    [
                        (row["manifest_id"], item["print_no"], item["cert_no"])
                        for item in entries
                    ],
                )
                conn.execute(
                    "UPDATE manifests SET indexed = 1 WHERE manifest_id = ?",
                    (row["manifest_id"],),
                )
            return len(rows)

    def backfill_status(self) -> dict:
        """整理进度：总数、已整理数与待整理数（含空清单，空清单也会被标记）。"""

        def read(conn: sqlite3.Connection):
            total = conn.execute("SELECT COUNT(*) FROM manifests").fetchone()[0]
            indexed = conn.execute(
                "SELECT COUNT(*) FROM manifests WHERE indexed = 1"
            ).fetchone()[0]
            return total, indexed

        total, indexed = self.read(read)
        return {
            "total_manifests": total,
            "indexed_manifests": indexed,
            "pending_manifests": total - indexed,
        }


def _extract_entries(items_json: str) -> list[dict]:
    """从清单正文里抽出 (print_no, cert_no) 条目；容错空/异常正文。"""
    import json

    try:
        items = json.loads(items_json)
    except (ValueError, TypeError):
        return []
    return [
        {"print_no": item.get("print_no", ""), "cert_no": item.get("cert_no", "")}
        for item in items
        if isinstance(item, dict) and item.get("cert_no")
    ]
