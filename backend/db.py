"""SQLite persistence layer for Payment Reconciliation & Live Webhooks."""
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).resolve().parent.parent / "reconcile.db"))


def get_db_path() -> Path:
    return Path(os.environ.get("DB_PATH", str(DEFAULT_DB_PATH)))


@contextmanager
def get_conn():
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reconciliation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_label TEXT NOT NULL,
                created_at TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                tie_out_json TEXT NOT NULL,
                exceptions_count INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS exceptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                issue_type TEXT NOT NULL,
                order_id TEXT NOT NULL,
                payment_id TEXT NOT NULL,
                amount TEXT NOT NULL,
                explanation TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'HIGH',
                FOREIGN KEY (run_id) REFERENCES reconciliation_runs(id)
            );

            CREATE TABLE IF NOT EXISTS webhook_events (
                event_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                created_at TEXT NOT NULL,
                received_at TEXT NOT NULL,
                gateway TEXT,
                order_id TEXT,
                payment_id TEXT,
                refund_id TEXT,
                amount TEXT,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webhook_rejections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT,
                reason TEXT NOT NULL,
                received_at TEXT NOT NULL,
                payload_preview TEXT
            );

            CREATE TABLE IF NOT EXISTS live_payments (
                payment_id TEXT PRIMARY KEY,
                gateway TEXT NOT NULL,
                order_id TEXT NOT NULL,
                amount TEXT NOT NULL,
                status TEXT NOT NULL,
                last_event_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS live_refunds (
                refund_id TEXT PRIMARY KEY,
                gateway TEXT NOT NULL,
                order_id TEXT NOT NULL,
                payment_id TEXT NOT NULL,
                amount TEXT NOT NULL,
                status TEXT NOT NULL,
                last_event_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )


def save_reconciliation_run(
    run_label: str,
    created_at: str,
    summary: Dict[str, Any],
    tie_out: Dict[str, Any],
    exceptions: List[Dict[str, Any]],
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO reconciliation_runs (run_label, created_at, summary_json, tie_out_json, exceptions_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_label, created_at, json.dumps(summary), json.dumps(tie_out), len(exceptions)),
        )
        run_id = cur.lastrowid
        conn.executemany(
            """
            INSERT INTO exceptions (run_id, issue_type, order_id, payment_id, amount, explanation, severity)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    run_id,
                    e["issue_type"],
                    e.get("order_id", ""),
                    e.get("payment_id", ""),
                    str(e["amount"]),
                    e["explanation"],
                    e.get("severity", "HIGH"),
                )
                for e in exceptions
            ],
        )
        return int(run_id)


def get_latest_run() -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM reconciliation_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        ex_rows = conn.execute(
            "SELECT issue_type, order_id, payment_id, amount, explanation, severity FROM exceptions WHERE run_id = ? ORDER BY CAST(amount AS REAL) DESC",
            (row["id"],),
        ).fetchall()
        return {
            "run_id": row["id"],
            "run_label": row["run_label"],
            "created_at": row["created_at"],
            "summary": json.loads(row["summary_json"]),
            "tie_out": json.loads(row["tie_out_json"]),
            "exceptions_count": row["exceptions_count"],
            "exceptions": [dict(r) for r in ex_rows],
        }
