"""FastAPI backend for Project 02: Payment Reconciliation & Live Webhook Receiver."""
import csv
import hashlib
import hmac
import io
import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend.db import get_conn, get_latest_run, init_db, save_reconciliation_run
from backend.reconciler import reconcile_directory, reconcile_from_tables, write_exceptions_csv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "02-payment-reconciliation" / "data"
if not DATA_DIR.exists():
    DATA_DIR = BASE_DIR / "data"
OUTPUT_CSV = BASE_DIR / "output" / "exceptions.csv"
STATIC_DIR = BASE_DIR / "static"

IST = timezone(timedelta(hours=5, minutes=30))

app = FastAPI(title="Pilgrim Payment Reconciliation Engine", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_webhook_secret() -> str:
    return os.environ.get("WEBHOOK_SECRET", "pilgrim_reconcile_secret_2026")


def now_ist_iso() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    if get_latest_run() is None and DATA_DIR.exists():
        res = reconcile_directory(DATA_DIR)
        save_reconciliation_run(
            run_label="November 2026 (Initial Dataset)",
            created_at=now_ist_iso(),
            summary=res["summary"],
            tie_out=res["tie_out"],
            exceptions=res["exceptions"],
        )
        write_exceptions_csv(res["exceptions"], OUTPUT_CSV)


@app.get("/")
def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not found")
    return FileResponse(index_file)


@app.get("/api/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "time": now_ist_iso()}


@app.get("/api/reconcile/latest")
def api_reconcile_latest() -> Dict[str, Any]:
    run = get_latest_run()
    if not run:
        raise HTTPException(status_code=404, detail="No reconciliation runs found")
    return run


@app.post("/api/reconcile/run")
def api_reconcile_run() -> Dict[str, Any]:
    if not DATA_DIR.exists():
        raise HTTPException(status_code=404, detail=f"Data directory not found: {DATA_DIR}")
    res = reconcile_directory(DATA_DIR)
    run_id = save_reconciliation_run(
        run_label=f"Dataset Run ({now_ist_iso()})",
        created_at=now_ist_iso(),
        summary=res["summary"],
        tie_out=res["tie_out"],
        exceptions=res["exceptions"],
    )
    write_exceptions_csv(res["exceptions"], OUTPUT_CSV)
    return {"run_id": run_id, **res}


@app.post("/api/reconcile/upload")
async def api_reconcile_upload(
    run_label: str = "Uploaded Monthly Batch",
    store_orders: UploadFile = File(...),
    razorpay_payments: UploadFile = File(...),
    cashfree_payments: UploadFile = File(...),
    razorpay_settlements: UploadFile = File(...),
    cashfree_settlements: UploadFile = File(...),
    refunds: UploadFile = File(...),
    chargebacks: UploadFile = File(...),
    cod_remittances: UploadFile = File(...),
    bank_statement: UploadFile = File(...),
) -> Dict[str, Any]:
    uploads = {
        "store_orders": store_orders,
        "razorpay_payments": razorpay_payments,
        "cashfree_payments": cashfree_payments,
        "razorpay_settlements": razorpay_settlements,
        "cashfree_settlements": cashfree_settlements,
        "refunds": refunds,
        "chargebacks": chargebacks,
        "cod_remittances": cod_remittances,
        "bank_statement": bank_statement,
    }
    tables: Dict[str, List[Dict[str, str]]] = {}
    for key, uf in uploads.items():
        raw = await uf.read()
        text = raw.decode("utf-8-sig")
        tables[key] = list(csv.DictReader(io.StringIO(text)))

    res = reconcile_from_tables(tables)
    run_id = save_reconciliation_run(
        run_label=run_label,
        created_at=now_ist_iso(),
        summary=res["summary"],
        tie_out=res["tie_out"],
        exceptions=res["exceptions"],
    )
    write_exceptions_csv(res["exceptions"], OUTPUT_CSV)
    return {"run_id": run_id, **res}


@app.get("/api/exceptions")
def api_exceptions(
    issue_type: Optional[str] = None,
    severity: Optional[str] = None,
    q: Optional[str] = None,
) -> Dict[str, Any]:
    run = get_latest_run()
    if not run:
        return {"exceptions": [], "total": 0}
    items = run["exceptions"]
    if issue_type:
        items = [e for e in items if e["issue_type"] == issue_type]
    if severity:
        items = [e for e in items if e["severity"] == severity]
    if q:
        ql = q.lower()
        items = [
            e for e in items
            if ql in e["order_id"].lower()
            or ql in e["payment_id"].lower()
            or ql in e["explanation"].lower()
            or ql in e["issue_type"].lower()
        ]
    return {"run_id": run["run_id"], "total": len(items), "exceptions": items}


@app.get("/api/exceptions/export")
def api_exceptions_export():
    run = get_latest_run()
    if not run:
        raise HTTPException(status_code=404, detail="No reconciliation run available")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["issue_type", "order_id", "payment_id", "amount", "explanation"])
    for e in run["exceptions"]:
        writer.writerow([e["issue_type"], e["order_id"], e["payment_id"], e["amount"], e["explanation"]])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="exceptions.csv"'},
    )


@app.post("/webhooks/payments")
async def webhook_payments(request: Request):
    raw_body = await request.body()
    sig_header = request.headers.get("X-Signature", "")
    event_id_header = request.headers.get("X-Event-Id", "")

    expected_sig = hmac.new(
        get_webhook_secret().encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    if not sig_header or not hmac.compare_digest(sig_header.lower(), expected_sig.lower()):
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO webhook_rejections (event_id, reason, received_at, payload_preview)
                VALUES (?, ?, ?, ?)
                """,
                (event_id_header, "INVALID_SIGNATURE", now_ist_iso(), raw_body[:300].decode("utf-8", errors="replace")),
            )
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event_id = event_id_header or payload.get("id", "")
    event_type = payload.get("type", "")
    created_at = payload.get("created_at", "")
    data = payload.get("data", {})
    if not event_id or not event_type:
        raise HTTPException(status_code=400, detail="Missing event id or type")

    received_at = now_ist_iso()
    gateway = data.get("gateway", "")
    order_id = data.get("order_id", "")
    payment_id = data.get("payment_id", "")
    refund_id = data.get("refund_id", "")
    amount = str(data.get("amount", "0"))

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT event_id FROM webhook_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if existing:
            return JSONResponse(
                status_code=200,
                content={"status": "duplicate_ignored", "event_id": event_id},
            )

        conn.execute(
            """
            INSERT INTO webhook_events (
                event_id, event_type, created_at, received_at,
                gateway, order_id, payment_id, refund_id, amount, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id, event_type, created_at, received_at,
                gateway, order_id, payment_id, refund_id, amount, raw_body.decode("utf-8"),
            ),
        )

        # Update live state with out-of-order protection
        if event_type in ("payment.captured", "payment.failed") and payment_id:
            new_status = "captured" if event_type == "payment.captured" else "failed"
            cur = conn.execute(
                "SELECT status, last_event_at FROM live_payments WHERE payment_id = ?", (payment_id,)
            ).fetchone()
            if cur is None:
                conn.execute(
                    """
                    INSERT INTO live_payments (payment_id, gateway, order_id, amount, status, last_event_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (payment_id, gateway, order_id, amount, new_status, created_at, received_at),
                )
            else:
                # Out-of-order safety: captured takes precedence over failed, otherwise newer timestamp wins
                should_update = (
                    (new_status == "captured" and cur["status"] != "captured")
                    or (created_at >= cur["last_event_at"] and cur["status"] != "captured")
                )
                if should_update:
                    conn.execute(
                        """
                        UPDATE live_payments
                        SET status = ?, last_event_at = ?, updated_at = ?
                        WHERE payment_id = ?
                        """,
                        (new_status, max(created_at, cur["last_event_at"]), received_at, payment_id),
                    )

        elif event_type in ("refund.processed", "refund.failed") and refund_id:
            new_status = "processed" if event_type == "refund.processed" else "failed"
            cur = conn.execute(
                "SELECT status, last_event_at FROM live_refunds WHERE refund_id = ?", (refund_id,)
            ).fetchone()
            if cur is None:
                conn.execute(
                    """
                    INSERT INTO live_refunds (refund_id, gateway, order_id, payment_id, amount, status, last_event_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (refund_id, gateway, order_id, payment_id, amount, new_status, created_at, received_at),
                )
            else:
                should_update = (
                    (new_status == "processed" and cur["status"] != "processed")
                    or (created_at >= cur["last_event_at"] and cur["status"] != "processed")
                )
                if should_update:
                    conn.execute(
                        """
                        UPDATE live_refunds
                        SET status = ?, last_event_at = ?, updated_at = ?
                        WHERE refund_id = ?
                        """,
                        (new_status, max(created_at, cur["last_event_at"]), received_at, refund_id),
                    )

    return {"status": "accepted", "event_id": event_id, "type": event_type}


@app.get("/api/webhooks/stats")
def api_webhook_stats() -> Dict[str, Any]:
    with get_conn() as conn:
        total_events = conn.execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0]
        by_type = {
            r["event_type"]: r["c"]
            for r in conn.execute("SELECT event_type, COUNT(*) AS c FROM webhook_events GROUP BY event_type").fetchall()
        }
        rejected_count = conn.execute("SELECT COUNT(*) FROM webhook_rejections").fetchone()[0]
        recent_rejections = [
            dict(r)
            for r in conn.execute("SELECT event_id, reason, received_at FROM webhook_rejections ORDER BY id DESC LIMIT 10").fetchall()
        ]
        pay_counts = {
            r["status"]: r["c"]
            for r in conn.execute("SELECT status, COUNT(*) AS c FROM live_payments GROUP BY status").fetchall()
        }
        ref_counts = {
            r["status"]: r["c"]
            for r in conn.execute("SELECT status, COUNT(*) AS c FROM live_refunds GROUP BY status").fetchall()
        }
        dup_live_orders = [
            dict(r)
            for r in conn.execute(
                """
                SELECT order_id, COUNT(*) AS capture_count, SUM(CAST(amount AS REAL)) AS total_captured
                FROM live_payments
                WHERE status = 'captured'
                GROUP BY order_id
                HAVING COUNT(*) > 1
                """
            ).fetchall()
        ]
        failed_live_refunds = [
            dict(r)
            for r in conn.execute(
                "SELECT refund_id, gateway, order_id, payment_id, amount, last_event_at FROM live_refunds WHERE status = 'failed'"
            ).fetchall()
        ]
        recent_events = [
            dict(r)
            for r in conn.execute(
                "SELECT event_id, event_type, gateway, order_id, payment_id, amount, created_at, received_at FROM webhook_events ORDER BY rowid DESC LIMIT 15"
            ).fetchall()
        ]
    return {
        "total_unique_events": total_events,
        "by_type": by_type,
        "rejected_forged_count": rejected_count,
        "recent_rejections": recent_rejections,
        "live_payments": pay_counts,
        "live_refunds": ref_counts,
        "live_duplicate_captures": dup_live_orders,
        "live_failed_refunds": failed_live_refunds,
        "recent_events": recent_events,
    }


@app.post("/api/webhooks/reset")
def api_webhook_reset() -> Dict[str, str]:
    with get_conn() as conn:
        conn.execute("DELETE FROM webhook_events")
        conn.execute("DELETE FROM webhook_rejections")
        conn.execute("DELETE FROM live_payments")
        conn.execute("DELETE FROM live_refunds")
    return {"status": "reset"}


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
