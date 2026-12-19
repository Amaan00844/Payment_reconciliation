"""Automated tests for Payment Reconciliation engine and Webhook receiver."""
import csv
import hashlib
import hmac
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.reconciler import reconcile_directory, write_exceptions_csv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "02-payment-reconciliation" / "data"


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test_reconcile.db"))
    monkeypatch.setenv("WEBHOOK_SECRET", "test_secret_123")


def test_reconciler_ties_to_zero():
    res = reconcile_directory(DATA_DIR)
    assert res["tie_out"]["unexplained_variance"] == "0.00"
    assert res["summary"]["total_orders"] == 5000
    assert res["summary"]["utc_boundary_orders_resolved"] == 22
    assert res["summary"]["next_month_boundary_payments_excluded"] == 9
    assert res["summary"]["cod_in_transit_count"] == 163
    assert len(res["exceptions"]) == 50


def test_exceptions_csv_schema(tmp_path):
    res = reconcile_directory(DATA_DIR)
    out = tmp_path / "exceptions.csv"
    write_exceptions_csv(res["exceptions"], out)
    with open(out, encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["issue_type", "order_id", "payment_id", "amount", "explanation"]
    assert len(rows) == 51
    for r in rows[1:]:
        assert r[0].isupper()
        assert float(r[3]) > 0
        assert len(r[4]) > 10


def _sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def test_webhook_hmac_idempotency_and_out_of_order():
    with TestClient(app) as client:
        # 1. Forged signature -> 401
        bad_evt = {"id": "evt_bad", "type": "payment.captured", "created_at": "2026-11-01T10:00:00+05:30",
                   "data": {"gateway": "razorpay", "payment_id": "pay_1", "order_id": "PG1", "amount": 500}}
        body = json.dumps(bad_evt).encode()
        r = client.post("/webhooks/payments", content=body, headers={"X-Event-Id": "evt_bad", "X-Signature": "deadbeef"})
        assert r.status_code == 401

        # 2. Valid capture event -> 200 accepted
        good_evt = {"id": "evt_ok_1", "type": "payment.captured", "created_at": "2026-11-01T10:05:00+05:30",
                    "data": {"gateway": "razorpay", "payment_id": "pay_1", "order_id": "PG1", "amount": 500}}
        body = json.dumps(good_evt).encode()
        r = client.post("/webhooks/payments", content=body, headers={"X-Event-Id": "evt_ok_1", "X-Signature": _sign("test_secret_123", body)})
        assert r.status_code == 200
        assert r.json()["status"] == "accepted"

        # 3. Duplicate delivery -> 200 duplicate_ignored
        r = client.post("/webhooks/payments", content=body, headers={"X-Event-Id": "evt_ok_1", "X-Signature": _sign("test_secret_123", body)})
        assert r.status_code == 200
        assert r.json()["status"] == "duplicate_ignored"

        # 4. Out-of-order earlier payment.failed must NOT overwrite captured!
        late_fail = {"id": "evt_late_fail", "type": "payment.failed", "created_at": "2026-11-01T10:01:00+05:30",
                     "data": {"gateway": "razorpay", "payment_id": "pay_1", "order_id": "PG1", "amount": 500}}
        body2 = json.dumps(late_fail).encode()
        r = client.post("/webhooks/payments", content=body2, headers={"X-Event-Id": "evt_late_fail", "X-Signature": _sign("test_secret_123", body2)})
        assert r.status_code == 200

        stats = client.get("/api/webhooks/stats").json()
        assert stats["total_unique_events"] == 2
        assert stats["rejected_forged_count"] == 1
        assert stats["live_payments"].get("captured") == 1
        assert stats["live_payments"].get("failed", 0) == 0
