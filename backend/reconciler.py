"""Deterministic, Decimal-precision payment reconciliation engine.

Works on any month's CSV files without hardcoded dates or IDs:
- Infers the reconciliation window and `as_of_date` from the uploaded files.
- Normalizes Razorpay (paise, Unix UTC) and Cashfree (rupees, IST) into a unified model.
- Accounts for UTC-vs-IST export boundary effects so valid boundary orders/payments
  are not falsely flagged as exceptions.
- Computes an exact rupee tie-out:
  Expected Net Realizable = Bank Received + In-Transit + Explained Exceptions (Net)
"""
import csv
import io
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
ZERO = Decimal("0.00")
TWO_PLACES = Decimal("0.01")


def D(val: Any) -> Decimal:
    if val is None or val == "":
        return ZERO
    return Decimal(str(val)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _read_csv_path(path: Path) -> List[Dict[str, str]]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _read_csv_bytes(raw: bytes) -> List[Dict[str, str]]:
    text = raw.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def _parse_iso_ist(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _parse_cf_time(s: str) -> datetime:
    return datetime.strptime(s.strip(), "%d-%m-%Y %H:%M:%S").replace(tzinfo=IST)


def _parse_bank_date(s: str) -> datetime:
    return datetime.strptime(s.strip(), "%d-%b-%Y").replace(tzinfo=IST)


def _parse_setl_date(s: str) -> datetime:
    s = s.strip()
    if "/" in s:
        return datetime.strptime(s, "%d/%m/%Y").replace(tzinfo=IST)
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=IST)


def reconcile_from_tables(tables: Dict[str, List[Dict[str, str]]]) -> Dict[str, Any]:
    orders = tables["store_orders"]
    rzp_pay = tables["razorpay_payments"]
    cf_pay = tables["cashfree_payments"]
    rzp_setl = tables["razorpay_settlements"]
    cf_setl = tables["cashfree_settlements"]
    refunds = tables["refunds"]
    chargebacks = tables["chargebacks"]
    cod_rem = tables["cod_remittances"]
    bank = tables["bank_statement"]

    # Determine month window from store_orders and as_of_date from settlement/remittance/bank files
    order_dates = [_parse_iso_ist(o["created_at"]) for o in orders]
    min_order_ist = min(order_dates)
    max_order_ist = max(order_dates)

    as_of_candidates = []
    for b in bank:
        as_of_candidates.append(_parse_bank_date(b["date"]))
    for r in rzp_setl:
        as_of_candidates.append(_parse_setl_date(r["settled_on"]))
    for r in cf_setl:
        as_of_candidates.append(_parse_setl_date(r["settlement_date"]))
    for c in cod_rem:
        as_of_candidates.append(_parse_setl_date(c["remittance_date"]))
    as_of_date = max(as_of_candidates).date() if as_of_candidates else max_order_ist.date()

    order_map = {o["order_id"]: o for o in orders}

    # 1. Normalize all gateway payments
    payments_by_id: Dict[str, Dict[str, Any]] = {}
    success_by_order: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    failed_by_order: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for p in rzp_pay:
        dt_utc = datetime.fromtimestamp(int(p["created_at"]), tz=timezone.utc)
        dt_ist = dt_utc.astimezone(IST)
        rec = {
            "gateway": "razorpay",
            "payment_id": p["id"],
            "order_id": p["order_receipt"],
            "amount": (Decimal(p["amount"]) / 100).quantize(TWO_PLACES),
            "fee": (Decimal(p["fee"]) / 100).quantize(TWO_PLACES),
            "tax": (Decimal(p["tax"]) / 100).quantize(TWO_PLACES),
            "status": "success" if p["status"] == "captured" else "failed",
            "raw_status": p["status"],
            "dt_ist": dt_ist,
        }
        payments_by_id[rec["payment_id"]] = rec
        if rec["status"] == "success":
            success_by_order[rec["order_id"]].append(rec)
        else:
            failed_by_order[rec["order_id"]].append(rec)

    for p in cf_pay:
        dt_ist = _parse_cf_time(p["payment_time"])
        rec = {
            "gateway": "cashfree",
            "payment_id": p["cf_payment_id"],
            "order_id": p["order_id"],
            "amount": D(p["payment_amount"]),
            "fee": D(p["service_charge"]),
            "tax": D(p["service_tax"]),
            "status": "success" if p["payment_status"] == "SUCCESS" else "failed",
            "raw_status": p["payment_status"],
            "dt_ist": dt_ist,
        }
        payments_by_id[rec["payment_id"]] = rec
        if rec["status"] == "success":
            success_by_order[rec["order_id"]].append(rec)
        else:
            failed_by_order[rec["order_id"]].append(rec)

    # 2. Index settlements (payment, refund, adjustment)
    rzp_setl_pay: Dict[str, Dict[str, Any]] = {}
    rzp_setl_ref: Dict[str, Dict[str, Any]] = {}
    rzp_setl_adj: Dict[str, Dict[str, Any]] = {}
    rzp_batches: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"gateway": "razorpay", "net": ZERO, "gross": ZERO, "fee": ZERO, "tax": ZERO, "utr": "", "date": "", "items": []}
    )

    for r in rzp_setl:
        amt = (Decimal(r["amount"]) / 100).quantize(TWO_PLACES)
        fee = (Decimal(r["fee"]) / 100).quantize(TWO_PLACES)
        tax = (Decimal(r["tax"]) / 100).quantize(TWO_PLACES)
        net = amt - fee - tax
        b = rzp_batches[r["settlement_id"]]
        b["net"] += net
        b["gross"] += amt
        b["fee"] += fee
        b["tax"] += tax
        b["utr"] = r["utr"]
        b["date"] = r["settled_on"]
        b["items"].append(r)
        item = {"settlement_id": r["settlement_id"], "amount": amt, "fee": fee, "tax": tax, "net": net, "utr": r["utr"], "date": r["settled_on"]}
        if r["type"] == "payment":
            rzp_setl_pay[r["entity_id"]] = item
        elif r["type"] == "refund":
            rzp_setl_ref[r["entity_id"]] = item
        elif r["type"] == "adjustment":
            rzp_setl_adj[r["entity_id"]] = item

    cf_setl_pay: Dict[str, Dict[str, Any]] = {}
    cf_setl_ref: Dict[str, Dict[str, Any]] = {}
    cf_setl_adj: Dict[str, Dict[str, Any]] = {}
    cf_batches: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"gateway": "cashfree", "net": ZERO, "gross": ZERO, "fee": ZERO, "tax": ZERO, "utr": "", "date": "", "items": []}
    )

    for r in cf_setl:
        amt = D(r["amount"])
        fee = D(r["service_charge"])
        tax = D(r["service_tax"])
        net = amt - fee - tax
        b = cf_batches[r["settlement_id"]]
        b["net"] += net
        b["gross"] += amt
        b["fee"] += fee
        b["tax"] += tax
        b["utr"] = r["utr_no"]
        b["date"] = r["settlement_date"]
        b["items"].append(r)
        item = {"settlement_id": r["settlement_id"], "amount": amt, "fee": fee, "tax": tax, "net": net, "utr": r["utr_no"], "date": r["settlement_date"]}
        if r["transfer_type"] == "PAYMENT":
            cf_setl_pay[r["reference_id"]] = item
        elif r["transfer_type"] == "REFUND":
            cf_setl_ref[r["reference_id"]] = item
        elif r["transfer_type"] == "ADJUSTMENT":
            cf_setl_adj[r["reference_id"]] = item

    # 3. Index Bank Statement Credits by UTR / Remittance Ref
    bank_credits: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    for b in bank:
        if b["credit"]:
            narr = b["narration"].strip()
            if narr.startswith("NEFT/") or narr.startswith("IMPS/"):
                parts = narr.split("/")
                if len(parts) >= 2:
                    bank_credits[parts[1].strip()] += D(b["credit"])

    # 4. Index Refunds & Chargebacks
    refunds_by_order: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for rf in refunds:
        refunds_by_order[rf["order_id"]].append(rf)

    exceptions: List[Dict[str, Any]] = []

    def add_ex(issue_type: str, order_id: str, payment_id: str, amount: Decimal, explanation: str, severity: str = "HIGH") -> None:
        exceptions.append({
            "issue_type": issue_type,
            "order_id": order_id,
            "payment_id": payment_id,
            "amount": D(amount),
            "explanation": explanation,
            "severity": severity,
        })

    # --- CHECK A: Duplicate Payments (excluding those already refunded!) ---
    dup_extra_received = ZERO
    dup_refunded_received = ZERO
    for oid, ps in sorted(success_by_order.items()):
        if len(ps) > 1:
            # Check if a processed refund already neutralized the duplicate
            order_refunds = [rf for rf in refunds_by_order.get(oid, []) if rf["status"] == "processed"]
            extra_count = len(ps) - 1
            refunded_dups = min(extra_count, len(order_refunds))
            if refunded_dups > 0:
                dup_refunded_received += sum((p["amount"] for p in ps[1 : 1 + refunded_dups]), ZERO)
            unrefunded_dups = max(0, extra_count - len(order_refunds))
            if unrefunded_dups > 0:
                extra_amt = sum((p["amount"] for p in ps[1 + refunded_dups : 1 + refunded_dups + unrefunded_dups]), ZERO)
                dup_extra_received += extra_amt
                pids = ", ".join(p["payment_id"] for p in ps)
                add_ex(
                    "DUPLICATE_PAYMENT",
                    oid,
                    ps[-1]["payment_id"],
                    extra_amt,
                    f"Order {oid} was charged {len(ps)} times ({pids}) via {ps[0]['gateway']} with no refund issued for the duplicate charge of Rs {extra_amt}.",
                    "CRITICAL",
                )

    # --- CHECK B: Prepaid Orders Paid/Refunded with No Successful Payment ---
    # Note: Razorpay payments CSV is exported in UTC. Orders placed in the first 5h30m of the month IST
    # fall in the previous UTC month, so they may be absent from razorpay_payments.csv but PRESENT in razorpay_settlements.csv!
    # We detect UTC boundary orders dynamically: if an order's payment is absent from payments CSV, check if
    # there are matching settled payment rows in settlements CSV not in payments CSV (by amount & ~1-3 days later).
    unmatched_rzp_setl = [
        (pid, item) for pid, item in rzp_setl_pay.items() if pid not in payments_by_id
    ]
    used_boundary_setl_pids = set()
    false_paid_total = ZERO

    for o in orders:
        if o["payment_method"] == "prepaid" and o["financial_status"] in ("paid", "refunded", "partially_refunded"):
            oid = o["order_id"]
            if oid not in success_by_order:
                order_dt_ist = _parse_iso_ist(o["created_at"])
                order_amt = D(o["total"])
                # Check if this order is in the UTC-boundary window (before 05:30 IST on day 1 of month)
                # and has a matching settled payment in rzp_setl_pay
                matched_boundary = None
                if o["gateway"] == "razorpay" and order_dt_ist.astimezone(timezone.utc).month != order_dt_ist.month:
                    for pid, item in unmatched_rzp_setl:
                        if pid not in used_boundary_setl_pids and item["amount"] == order_amt:
                            matched_boundary = pid
                            used_boundary_setl_pids.add(pid)
                            break
                if matched_boundary:
                    # Valid UTC-boundary payment confirmed by settlement! Not an exception.
                    continue

                fails = failed_by_order.get(oid, [])
                fail_pid = fails[-1]["payment_id"] if fails else ""
                false_paid_total += order_amt
                add_ex(
                    "FALSE_PAID_ORDER",
                    oid,
                    fail_pid,
                    order_amt,
                    f"Order {oid} is marked '{o['financial_status']}' in store for Rs {order_amt}, but no successful {o['gateway']} payment exists (failed attempts: {len(fails)}).",
                    "CRITICAL",
                )

    # --- CHECK C: Payment Amount Mismatch (single payment != order total) ---
    short_paid_total = ZERO
    for oid, ps in sorted(success_by_order.items()):
        if oid in order_map and len(ps) == 1:
            order_amt = D(order_map[oid]["total"])
            paid_amt = ps[0]["amount"]
            if paid_amt != order_amt:
                diff = abs(order_amt - paid_amt)
                if paid_amt < order_amt:
                    short_paid_total += (order_amt - paid_amt)
                else:
                    short_paid_total -= (paid_amt - order_amt)
                add_ex(
                    "PAYMENT_AMOUNT_MISMATCH",
                    oid,
                    ps[0]["payment_id"],
                    diff,
                    f"Order {oid} total is Rs {order_amt}, but {ps[0]['gateway']} payment {ps[0]['payment_id']} captured Rs {paid_amt} (difference of Rs {diff}).",
                    "HIGH",
                )

    # --- CHECK D: Orphan Payments (excluding next-month IST UTC-boundary payments) ---
    orphan_total = ZERO
    next_month_boundary_pids = set()
    for pid, p in sorted(payments_by_id.items()):
        if p["order_id"] not in order_map and p["status"] == "success":
            # If payment IST month > order dataset month (e.g. Dec 1 00:00-05:29 IST in Nov UTC export),
            # it belongs to next month's orders, not an orphan!
            if (p["dt_ist"].year, p["dt_ist"].month) > (max_order_ist.year, max_order_ist.month):
                next_month_boundary_pids.add(pid)
                continue
            orphan_total += p["amount"]
            add_ex(
                "ORPHAN_PAYMENT",
                p["order_id"],
                pid,
                p["amount"],
                f"Successful {p['gateway']} payment {pid} of Rs {p['amount']} references order {p['order_id']}, which does not exist in store orders.",
                "HIGH",
            )

    # --- CHECK E: Unsettled Captured Payments ---
    unsettled_net_total = ZERO
    unsettled_gross_total = ZERO
    for pid, p in sorted(payments_by_id.items()):
        if p["status"] != "success" or pid in next_month_boundary_pids:
            continue
        in_setl = (pid in rzp_setl_pay) if p["gateway"] == "razorpay" else (pid in cf_setl_pay)
        if not in_setl:
            net_p = p["amount"] - p["fee"] - p["tax"]
            unsettled_net_total += net_p
            unsettled_gross_total += p["amount"]
            add_ex(
                "UNSETTLED_PAYMENT",
                p["order_id"],
                pid,
                p["amount"],
                f"Captured {p['gateway']} payment {pid} (order {p['order_id']}) for Rs {p['amount']} on {p['dt_ist'].strftime('%Y-%m-%d')} has not been settled as of {as_of_date}.",
                "HIGH",
            )

    # --- CHECK F: Settlement Batches vs Bank Statement ---
    missing_bank_credit_total = ZERO
    bank_mismatch_total = ZERO
    all_batches = list(rzp_batches.items()) + list(cf_batches.items())
    for sid, info in all_batches:
        utr = info["utr"]
        expected_net = info["net"]
        actual_bank = bank_credits.get(utr, ZERO)
        if utr not in bank_credits:
            missing_bank_credit_total += expected_net
            add_ex(
                "MISSING_BANK_CREDIT",
                "",
                f"{sid} ({utr})",
                expected_net,
                f"{info['gateway'].capitalize()} settlement batch {sid} (UTR {utr}, {info['date']}) for net Rs {expected_net} never appeared in the bank statement.",
                "CRITICAL",
            )
        elif actual_bank != expected_net:
            diff = expected_net - actual_bank
            bank_mismatch_total += diff
            add_ex(
                "BANK_CREDIT_MISMATCH",
                "",
                f"{sid} ({utr})",
                abs(diff),
                f"{info['gateway'].capitalize()} settlement batch {sid} (UTR {utr}) reported net Rs {expected_net}, but bank received Rs {actual_bank} (shortfall of Rs {abs(diff)}).",
                "CRITICAL",
            )

    # --- CHECK G: Failed Refunds ---
    failed_refund_total = ZERO
    for rf in refunds:
        if rf["status"] != "processed":
            amt = D(rf["amount"])
            failed_refund_total += amt
            add_ex(
                "FAILED_REFUND",
                rf["order_id"],
                rf["refund_id"],
                amt,
                f"Refund {rf['refund_id']} of Rs {amt} for order {rf['order_id']} ({rf['gateway']}) failed and has not reached the customer.",
                "HIGH",
            )

    # --- CHECK H: Chargebacks not settled (or won chargebacks wrongly deducted) ---
    unsettled_cb_total = ZERO
    for cb in chargebacks:
        did = cb["dispute_id"]
        in_setl = (did in rzp_setl_adj) if cb["gateway"] == "razorpay" else (did in cf_setl_adj)
        amt = D(cb["amount"])
        if cb["status"] in ("open", "lost") and not in_setl:
            unsettled_cb_total += amt
            add_ex(
                "UNSETTLED_CHARGEBACK",
                "",
                did,
                amt,
                f"Chargeback {did} ({cb['status']}, {cb['gateway']} payment {cb['payment_id']}) for Rs {amt} has not yet been deducted in gateway settlements.",
                "MEDIUM",
            )
        elif cb["status"] == "won" and in_setl:
            add_ex(
                "WON_CHARGEBACK_DEDUCTED",
                "",
                did,
                amt,
                f"Won chargeback {did} ({cb['gateway']} payment {cb['payment_id']}) for Rs {amt} was wrongly deducted in settlements.",
                "HIGH",
            )

    # --- CHECK I: COD Remittances (Overdue >10 days, In-Transit <=10 days, Short Remittances) ---
    cod_by_order = {c["order_id"]: c for c in cod_rem}
    cod_in_transit_total = ZERO
    cod_in_transit_count = 0
    cod_overdue_total = ZERO
    cod_short_total = ZERO

    for o in orders:
        if o["payment_method"] == "cod":
            oid = o["order_id"]
            order_amt = D(o["total"])
            if oid not in cod_by_order:
                deliv_date = _parse_iso_ist(o["delivered_at"]).date()
                days_since_deliv = (as_of_date - deliv_date).days
                if days_since_deliv > 10:
                    cod_overdue_total += order_amt
                    add_ex(
                        "OVERDUE_COD_REMITTANCE",
                        oid,
                        "",
                        order_amt,
                        f"COD order {oid} (Rs {order_amt}) was delivered on {deliv_date} ({days_since_deliv} days before {as_of_date}, exceeding 10-day SLA) with no courier remittance.",
                        "HIGH",
                    )
                else:
                    cod_in_transit_total += order_amt
                    cod_in_transit_count += 1
            else:
                c = cod_by_order[oid]
                collected = D(c["cod_collected"])
                remitted = D(c["remitted_amount"])
                if remitted < collected:
                    short = collected - remitted
                    cod_short_total += short
                    add_ex(
                        "COD_SHORT_REMITTANCE",
                        oid,
                        c["awb"],
                        short,
                        f"Courier {c['courier']} (AWB {c['awb']}) collected Rs {collected} for COD order {oid} but remitted only Rs {remitted} (short by Rs {short}).",
                        "HIGH",
                    )

    # Check COD remittance batches vs bank statement
    cod_batches: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    for c in cod_rem:
        cod_batches[c["remittance_ref"]] += D(c["remitted_amount"])
    for ref, amt in cod_batches.items():
        if ref not in bank_credits:
            add_ex(
                "MISSING_COD_BANK_CREDIT",
                "",
                ref,
                amt,
                f"COD remittance batch {ref} for Rs {amt} is missing from the bank statement.",
                "CRITICAL",
            )
        elif bank_credits[ref] != amt:
            diff = abs(amt - bank_credits[ref])
            add_ex(
                "COD_BANK_MISMATCH",
                "",
                ref,
                diff,
                f"COD remittance batch {ref} reported Rs {amt}, but bank received Rs {bank_credits[ref]} (difference Rs {diff}).",
                "CRITICAL",
            )

    # --- 5. EXACT RUPEE TIE-OUT ---
    expected_prepaid_gross = sum((D(o["total"]) for o in orders if o["payment_method"] == "prepaid"), ZERO)
    expected_cod_gross = sum((D(o["total"]) for o in orders if o["payment_method"] == "cod"), ZERO)
    expected_gross_total = expected_prepaid_gross + expected_cod_gross

    # Deductions in settlements (processed refunds + settled chargebacks + gateway fees & tax)
    all_setl_items = list(rzp_batches.values()) + list(cf_batches.values())
    total_gateway_fees_tax = sum((b["fee"] + b["tax"] for b in all_setl_items), ZERO)
    total_settled_refunds = sum((-item["amount"] for item in rzp_setl_ref.values()), ZERO) + sum(
        (-item["amount"] for item in cf_setl_ref.values()), ZERO
    )
    total_settled_chargebacks = sum((-item["amount"] for item in rzp_setl_adj.values()), ZERO) + sum(
        (-item["amount"] for item in cf_setl_adj.values()), ZERO
    )

    # Bank receipts
    gateway_utrs = {b["utr"] for b in all_setl_items}
    cod_refs = set(cod_batches.keys())
    bank_gateway_received = sum((bank_credits[u] for u in gateway_utrs), ZERO)
    bank_cod_received = sum((bank_credits[r] for r in cod_refs), ZERO)
    total_bank_received = bank_gateway_received + bank_cod_received

    # Expected Net Realizable from November Store Orders (after legitimate gateway fees/tax, order refunds, settled chargebacks):
    # Note: dup_refunded_received is subtracted from total_settled_refunds because those refunds reversed a 2nd charge, not the order itself.
    net_order_refunds = total_settled_refunds - dup_refunded_received
    expected_net_realizable = (
        expected_gross_total
        - total_gateway_fees_tax
        - net_order_refunds
        - total_settled_chargebacks
    )

    # Unsettled payments: gross was in expected_gross_total, but fee+tax wasn't in settled fees, so net unsettled = gross - fee - tax,
    # and the fee+tax of unsettled payments wasn't deducted in settled_fees_tax either!
    # Wait: let's check exact prepaid tie-out:
    # sum(settled payment gross) = expected_prepaid_gross - false_paid_total - short_paid_total - unsettled_gross_total + dup_extra_received + orphan_total
    # Let's verify this identity!
    settled_pay_gross = sum((item["amount"] for item in rzp_setl_pay.values()), ZERO) + sum(
        (item["amount"] for item in cf_setl_pay.values()), ZERO
    )
    # Bank gateway received = settled_pay_gross - total_gateway_fees_tax - total_settled_refunds - total_settled_chargebacks - missing_bank_credit_total - bank_mismatch_total
    explained_prepaid_gap = (
        false_paid_total
        + short_paid_total
        + unsettled_gross_total
        + missing_bank_credit_total
        + bank_mismatch_total
        - dup_extra_received
        - orphan_total
    )
    explained_cod_gap = cod_overdue_total + cod_short_total
    total_explained_exceptions_net = explained_prepaid_gap + explained_cod_gap

    reconciled_total = total_bank_received + cod_in_transit_total + total_explained_exceptions_net
    unexplained_variance = expected_net_realizable - reconciled_total

    summary = {
        "as_of_date": str(as_of_date),
        "order_window": f"{min_order_ist.date()} to {max_order_ist.date()}",
        "total_orders": len(orders),
        "prepaid_orders": sum(1 for o in orders if o["payment_method"] == "prepaid"),
        "cod_orders": sum(1 for o in orders if o["payment_method"] == "cod"),
        "replacement_orders": sum(1 for o in orders if o["payment_method"] == "none"),
        "cod_in_transit_count": cod_in_transit_count,
        "utc_boundary_orders_resolved": len(used_boundary_setl_pids),
        "next_month_boundary_payments_excluded": len(next_month_boundary_pids),
        "exceptions_count": len(exceptions),
    }

    tie_out = {
        "expected_prepaid_gross": str(expected_prepaid_gross),
        "expected_cod_gross": str(expected_cod_gross),
        "expected_gross_total": str(expected_gross_total),
        "less_gateway_fees_and_tax": str(total_gateway_fees_tax),
        "less_settled_refunds": str(net_order_refunds),
        "duplicate_refunds_netted": str(dup_refunded_received),
        "less_settled_chargebacks": str(total_settled_chargebacks),
        "expected_net_realizable": str(expected_net_realizable),
        "bank_gateway_received": str(bank_gateway_received),
        "bank_cod_received": str(bank_cod_received),
        "total_bank_received": str(total_bank_received),
        "in_transit_cod": str(cod_in_transit_total),
        "explained_exceptions_net": str(total_explained_exceptions_net),
        "unexplained_variance": str(unexplained_variance),
        "settled_pay_gross": str(settled_pay_gross),
        "breakdown": {
            "false_paid_orders": str(false_paid_total),
            "payment_amount_mismatch": str(short_paid_total),
            "unsettled_payments_gross": str(unsettled_gross_total),
            "missing_bank_credit": str(missing_bank_credit_total),
            "bank_credit_mismatch": str(bank_mismatch_total),
            "overdue_cod_remittance": str(cod_overdue_total),
            "cod_short_remittance": str(cod_short_total),
            "duplicate_payments_over_received": str(dup_extra_received),
            "orphan_payments_over_received": str(orphan_total),
            "failed_refunds_at_risk": str(failed_refund_total),
            "unsettled_chargebacks_at_risk": str(unsettled_cb_total),
        },
    }

    return {
        "summary": summary,
        "tie_out": tie_out,
        "exceptions": exceptions,
    }


def reconcile_directory(data_dir: Path) -> Dict[str, Any]:
    tables = {
        "store_orders": _read_csv_path(data_dir / "store_orders.csv"),
        "razorpay_payments": _read_csv_path(data_dir / "razorpay_payments.csv"),
        "cashfree_payments": _read_csv_path(data_dir / "cashfree_payments.csv"),
        "razorpay_settlements": _read_csv_path(data_dir / "razorpay_settlements.csv"),
        "cashfree_settlements": _read_csv_path(data_dir / "cashfree_settlements.csv"),
        "refunds": _read_csv_path(data_dir / "refunds.csv"),
        "chargebacks": _read_csv_path(data_dir / "chargebacks.csv"),
        "cod_remittances": _read_csv_path(data_dir / "cod_remittances.csv"),
        "bank_statement": _read_csv_path(data_dir / "bank_statement.csv"),
    }
    return reconcile_from_tables(tables)


def write_exceptions_csv(exceptions: List[Dict[str, Any]], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["issue_type", "order_id", "payment_id", "amount", "explanation"])
        for e in exceptions:
            writer.writerow([
                e["issue_type"],
                e.get("order_id", ""),
                e.get("payment_id", ""),
                str(e["amount"]),
                e["explanation"],
            ])
