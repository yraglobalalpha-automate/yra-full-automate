"""READ-ONLY (2026-12-02): the last DAYS days of orders with PRICES and PRODUCT NAMES, one block per order -
built to diagnose the user's "many wrong amazon orders on all stores" report. Prints order id / status / date /
totals and each product line's sku, quantity, unit price and product name. NEVER prints buyer or address fields
(same safety rule as orders_lookup.py). Writes orders_recent.csv as an artifact. Writes nothing anywhere else.
Env: DAYS (default 3), STATUS (optional filter), MAX_PAGES (default 30)."""
import csv
import os
import time
from datetime import datetime, timedelta, timezone

from onbuy_client import BASE_URL, OnBuyClient

DAYS = int(os.getenv("DAYS") or "3")
MAX_PAGES = int(os.getenv("MAX_PAGES") or "30")


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def order_time(o):
    for k in ("date", "created", "created_at", "order_date"):
        v = o.get(k)
        if isinstance(v, str) and v[:4].isdigit():
            try:
                return datetime.strptime(v[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
    return None


def main():
    onbuy = OnBuyClient()
    if not onbuy.authenticate():
        raise SystemExit("OnBuy auth failed")
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=DAYS)
    rows, seen, oldest, offset = [], 0, None, 0
    for page in range(MAX_PAGES):
        params = {"site_id": onbuy.site_id, "limit": 100, "offset": offset, "sort[created]": "desc"}
        if os.getenv("STATUS"):
            params["filter[status]"] = os.getenv("STATUS")
        resp = onbuy._send("GET", f"{BASE_URL}/orders", what="orders page", params=params, timeout=90)
        if resp.status_code == 429:
            print("rate limited - waiting 90s")
            time.sleep(90)
            continue
        if resp.status_code != 200:
            print(f"HTTP {resp.status_code}: {resp.text[:300]}")
            return
        body = resp.json()
        results = body.get("results") if isinstance(body, dict) else body
        if not isinstance(results, list) or not results:
            break
        for o in results:
            seen += 1
            t = order_time(o)
            if t and (oldest is None or t < oldest):
                oldest = t
            if t and t < cutoff:
                continue
            print(f"\nORDER {o.get('order_id')} | {o.get('status')} | {o.get('date')} | "
                  f"subtotal {o.get('price_subtotal')} | delivery {o.get('price_delivery')} | "
                  f"total {o.get('price_total')} {o.get('currency_code') or ''} | fee {o.get('sales_fee_inc_VAT')}")
            for d in walk(o):
                if d.get("sku") is None:
                    continue
                name = str(d.get("product_name") or d.get("name") or "")[:90]
                print(f"   LINE sku {d.get('sku')} | qty {d.get('quantity')} | unit {d.get('unit_price') or d.get('price')} | {name}")
                rows.append({"order_id": o.get("order_id"), "status": o.get("status"), "date": o.get("date"),
                             "order_total": o.get("price_total"), "sku": d.get("sku"), "qty": d.get("quantity"),
                             "unit_price": d.get("unit_price") or d.get("price"), "name": name})
        print(f"-- page {page + 1}: scanned {seen} order(s), oldest {oldest}")
        if oldest and oldest < cutoff:
            break
        if len(results) < 100:
            break
        offset += 100
        time.sleep(1.0)
    with open("orders_recent.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["order_id", "status", "date", "order_total", "sku", "qty", "unit_price", "name"])
        w.writeheader()
        w.writerows(rows)
    print(f"\nDONE: {len(rows)} product line(s) in the last {DAYS} day(s); scanned {seen}, oldest {oldest}; wrote orders_recent.csv")


if __name__ == "__main__":
    main()
