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
"""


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
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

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
