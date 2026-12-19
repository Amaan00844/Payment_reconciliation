# BUILD_LOG — Project 02: Payment Reconciliation

## 1. The Problem & Who I Designed For
An online beauty brand processing ~5,000 orders/month across Razorpay, Cashfree, and Courier COD (Delhivery, Bluedart, Xpressbees) currently reconciles in spreadsheets at month-end. Problems—like duplicate customer charges, orders marked `paid` when the payment actually failed, missing bank settlements, and short COD remittances—surface weeks late or never.

I designed this system for the **Finance & Operations team** so they can answer at any moment:
1. How much net cash should have arrived, how much hit the bank, and how much is legitimately in transit?
2. Which exact orders, payments, settlements, or AWBs have an exception, how many rupees are at stake, and why?
3. What is happening in real time via gateway webhooks—without trusting unverified payloads or breaking on duplicate/out-of-order delivery?

## 2. System Architecture & Data Flow
```
  [9 Monthly CSVs] ──▶ [Deterministic Reconciler (Decimal)] ──▶ [SQLite / Postgres DB]
                              │                                         │
                              ▼                                         ▼
                     [output/exceptions.csv]                 [FastAPI REST + Static UI]
                                                                        ▲
  [Gateway Webhooks] ──▶ [POST /webhooks/payments] ─────────────────────┘
   (webhook_emitter.py)    ├─ HMAC-SHA256 verification (401 on tamper)
                           ├─ X-Event-Id idempotency (200 duplicate_ignored)
                           └─ Out-of-order state guard (captured > failed)
```

- **Backend**: FastAPI (`backend/main.py`) + `Decimal`-precision engine (`backend/reconciler.py`).
- **Database**: SQLite (`reconcile.db` with WAL mode) storing reconciliation runs, exceptions, verified webhook events, rejected/forged webhook attempts, and live payment/refund state.
- **Frontend**: Single-page Finance Console (`static/index.html`) with KPI cards, Rupee Tie-Out Ledger, searchable/filterable Exceptions table, Live Webhooks monitor, and a 9-CSV Upload form for future months.

## 3. Key Decisions & Trade-offs
1. **`Decimal` over `float`**: Financial reconciliation cannot tolerate binary floating-point rounding drift. All paise-to-rupee conversions and ledger sums use `decimal.Decimal` quantized to `0.01`.
2. **Dynamic date-window & `as_of_date` inference**: Instead of hardcoding November 2026 or `2026-12-09`, the engine infers the order window from `store_orders.csv` and `as_of_date` from the latest date across bank/settlement/remittance files. Uploading next month's CSVs works with zero code changes.
3. **Single-service deployment (FastAPI + Tailwind SPA)**: Serving the dashboard directly from FastAPI avoids CORS/multi-service complexity on free-tier hosting (Render/Railway) while keeping a clean REST API.

## 4. Cases Handled (Including Non-Obvious Data Quirks)
- **UTC vs. IST Export Boundary (avoiding 31 false positives)**:
  - `razorpay_payments.csv` was exported for November in **UTC** (starting `2026-11-01 00:00 UTC` = `05:30 IST`).
  - **22 prepaid Razorpay orders** placed between `00:00` and `05:29 IST` on Nov 1 are absent from `razorpay_payments.csv`, but ARE settled in `razorpay_settlements.csv`. Our engine cross-checks settlement rows and resolves all 22 without false-flagging them.
  - **9 Razorpay payments** on `2026-12-01 00:00–05:29 IST` (`PG120...`) fell into the Nov 30 UTC window; they are excluded from November orphan/unsettled flags.
- **Refunded Duplicate Payments (avoiding 4 false positives)**:
  - 8 orders had 2 successful payments, but **4** (`PG100140`, `PG101358`, `PG103869`, `PG104092`) already had a `processed` refund for the duplicate charge. Only the **4 unrefunded** duplicates are flagged as `DUPLICATE_PAYMENT`, and the 4 duplicate-charge refunds (`₹2,242.30`) are netted out of order refunds so the ledger ties to **₹0.00**.
- **COD 10-Day SLA (`In Transit` vs `Overdue`)**:
  - 173 delivered COD orders have no remittance yet. **163** were delivered within 10 days of `2026-12-09` (`₹1,85,327.35` -> **In Transit**); only the **10** delivered `<= 2026-11-29` (`₹10,131.55`) are flagged as `OVERDUE_COD_REMITTANCE`.
- **All 50 Flagged Exceptions**:
  - `OVERDUE_COD_REMITTANCE` (10), `UNSETTLED_PAYMENT` (7), `ORPHAN_PAYMENT` (6), `FALSE_PAID_ORDER` (5), `PAYMENT_AMOUNT_MISMATCH` (5), `COD_SHORT_REMITTANCE` (5), `DUPLICATE_PAYMENT` (4), `FAILED_REFUND` (4), `UNSETTLED_CHARGEBACK` (2), `MISSING_BANK_CREDIT` (1 — `UTR231010945975` ₹79,720.43), `BANK_CREDIT_MISMATCH` (1 — `UTR919520984634` ₹250.00 shortfall).
- **Webhook Messiness**:
  - Forged `evt_forged_000001` rejected with `401` and logged.
  - Duplicate deliveries ignored idempotently via `X-Event-Id`.
  - Out-of-order `payment.failed` arriving after `payment.captured` does not regress payment state.

## 5. What Didn't Work & Where I Corrected the AI
- **Initial `₹-2,242.30` variance**: The first tie-out pass showed an unexplained `-₹2,242.30` variance. Tracing it revealed that `total_settled_refunds` included the 4 refunds that reversed *duplicate* charges (`PG100140`, `PG101358`, `PG103869`, `PG104092`), while `expected_gross_total` only counted 1x per order. Netting duplicate-charge refunds brought `unexplained_variance` to **`0.00`**.

## 6. What's Missing / Fragile & What I'd Do Next
- Add PostgreSQL (`DATABASE_URL`) support alongside SQLite for multi-worker horizontal scaling.
- Add role-based auth (Basic/JWT) for the finance dashboard and an automated daily cron/email digest for new exceptions.
- Add "Mark Resolved / Add Note" workflow on individual exceptions in the UI.

## 7. Rough Running Cost
- **₹0 / month** on free-tier hosting (Render/Railway free web service + SQLite, zero paid LLM API calls since reconciliation is 100% deterministic).
