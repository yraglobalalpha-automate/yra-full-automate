"""Order guard (2026-12-14, boss-approved fix 4): minutes after an OnBuy order, re-check
the ordered product's Amazon source LIVE (the Keepa fetch forces a page crawl by default,
KEEPA_UPDATE_HOURS=0). A source that is dead or held at that moment gets the listing and
the sheet row zeroed at once, so a second buyer cannot order a product the first order
just emptied - the gap the rotation alone cannot close.

Reads orders only for their SKUs; no buyer data is ever printed. A row whose sheet Stock
is already 0 is skipped (idempotent across overlapping cycles).

env: ORDER_LOOKBACK_MIN (default 240), DRY_RUN=1 to report without writing.
"""
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import gspread
from oauth2client.service_account import ServiceAccountCredentials

import sheet_tabs
from keepa_client import KeepaClient, get_amazon_data, parse_asin
from onbuy_client import BASE_URL, OnBuyClient
from retry_utils import with_retry

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

SHEET_NAME = "YRA_Full_Feed_Master"
LOOKBACK_MIN = int(os.getenv("ORDER_LOOKBACK_MIN") or "240")
DRY_RUN = (os.getenv("DRY_RUN") or "0").strip().lower() in ("1", "yes", "true")
MAX_PAGES = 5


def order_skus(order):
    """Distinct SKUs inside one order payload (OnBuy nests/repeats its product dicts)."""
    seen, out, stack = set(), [], [order]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            sku = str(node.get("sku") or "").strip()
            if sku and ("quantity" in node or "name" in node) and sku not in seen:
                seen.add(sku)
                out.append(sku)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return out


def recent_order_skus(onbuy):
    """SKUs on orders created in the last LOOKBACK_MIN minutes, newest first."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=LOOKBACK_MIN)
    skus, offset = [], 0
    for _ in range(MAX_PAGES):
        params = {"site_id": onbuy.site_id, "limit": 100, "offset": offset, "sort[created]": "desc"}
        resp = onbuy._send("GET", f"{BASE_URL}/orders", what="orders page", params=params, timeout=90)
        if resp.status_code != 200:
            log.warning("orders page HTTP %s - stopping", resp.status_code)
            break
        results = (resp.json() or {}).get("results") or []
        if not results:
            break
        stop = False
        for order in results:
            when = None
            for k in ("date", "created", "created_at", "order_date"):
                v = order.get(k)
                if isinstance(v, str) and v[:4].isdigit():
                    try:
                        when = datetime.strptime(v[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
                        break
                    except ValueError:
                        pass
            if when and when < cutoff:
                stop = True
                break
            skus.extend(order_skus(order))
        if stop:
            break
        offset += 100
    return list(dict.fromkeys(skus))


def amazon_row_fields(row):
    """(sku, asin, stock, price) for an Amazon-sourced sheet row, else None."""
    sku = str(row.get("SKU") or "").replace(",", "").strip()
    # The sheets name it "Supplier URL" (every store; "Supplier Link" kept as a guard).
    # The wrong name here made the guard match NOTHING for its first two days - the
    # 2026-12-16 Kidoomi Fitbit order (801585553826) slipped through exactly this hole.
    link = str(row.get("Supplier URL") or row.get("Supplier Link") or "")
    if not sku or "amazon." not in link.lower():
        return None
    asin = parse_asin(link)
    if not asin:
        return None
    try:
        stock = int(float(str(row.get("Stock") or "").replace(",", "") or 0))
    except (TypeError, ValueError):
        stock = 0
    try:
        price = float(str(row.get("Selling Price (£)") or "").replace(",", "") or 0)
    except (TypeError, ValueError):
        price = 0.0
    return sku, asin, stock, price


def amazon_rows(book):
    """SKU -> (tab, rownum, asin, sheet_stock, price) for Amazon-sourced rows, both tabs."""
    tabs = [sheet_tabs.product_sheet(book)]
    try:
        amz = book.worksheet("Amazon")
        if amz.title != tabs[0].title:
            tabs.append(amz)
    except gspread.exceptions.WorksheetNotFound:
        pass
    out = {}
    for tab in tabs:
        for idx, row in enumerate(tab.get_all_records()):
            fields = amazon_row_fields(row)
            if not fields:
                continue
            sku, asin, stock, price = fields
            if sku not in out:
                out[sku] = (tab, idx + 2, asin, stock, price)
    return out


def rows_by_asin(rows):
    """ASIN -> [(sku, tab, rownum, stock, price)] from the amazon_rows() map. One dead
    source must zero EVERY row that sells it (2026-12-18: the £497 pair 905972389521 /
    905960603523 - the guard zeroed the ordered row and its twin stayed live a day)."""
    out = {}
    for sku, (tab, rownum, asin, stock, price) in rows.items():
        out.setdefault(asin, []).append((sku, tab, rownum, stock, price))
    return out


def zero_row(onbuy, tab, rownum, sku, price, note):
    if DRY_RUN:
        log.info("DRY RUN - would zero %s (%s row %s): %s", sku, tab.title, rownum, note)
        return
    if price > 0:
        onbuy.update_listing(sku=sku, price=price, stock=0)
    else:
        log.warning("%s has no sheet price - sheet zeroed only, listing untouched", sku)
    header = tab.row_values(1)
    for name, value in (("Stock", "0"), ("Sync Status", note)):
        if name in header:
            with_retry(lambda c=header.index(name) + 1, v=value: tab.update_cell(rownum, c, v),
                       what=f"sheet write {name}", max_attempts=3)


def main():
    onbuy = OnBuyClient()
    if not onbuy.authenticate():
        raise SystemExit("OnBuy auth failed")
    skus = recent_order_skus(onbuy)
    log.info("orders window %s min: %s distinct SKU(s)", LOOKBACK_MIN, len(skus))
    if not skus:
        return
    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    book = with_retry(lambda: gspread.authorize(creds).open(SHEET_NAME), what="sheet open", max_attempts=3)
    rows = amazon_rows(book)
    hits = [(sku, rows[sku]) for sku in skus if sku in rows]
    log.info("%s of them are Amazon-sourced rows", len(hits))
    if not hits:
        return
    client = KeepaClient(os.environ["KEEPA_API_KEY"])
    try:
        products = client.fetch_products([asin for _, (_, _, asin, _, _) in hits])
    except Exception as exc:  # noqa: BLE001 - a drained token bucket must not fail the run (the chain would die)
        log.warning("Keepa fetch failed (%s) - skipping this cycle, the next one retries in ~15 min", str(exc)[:200])
        return
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    twins = rows_by_asin(rows)
    zeroed = 0
    done_asins = set()
    for sku, (tab, rownum, asin, stock, price) in hits:
        if asin in done_asins:
            continue
        done_asins.add(asin)
        available, data = get_amazon_data(asin, products)
        avail_text = data.get("amazon_availability") or ""
        if available:
            log.info("OK   %s %s - source alive (%s)", sku, asin, avail_text)
            continue
        live = [(s_, t_, rn_, p_) for s_, t_, rn_, st_, p_ in twins.get(asin, []) if st_ > 0]
        if not live:
            log.info("HELD %s %s - already at 0 (%s)", sku, asin, avail_text)
            continue
        for s_, t_, rn_, p_ in live:
            note = f"Order guard {stamp}: source out of stock after order ({avail_text}) - stock zeroed"
            zero_row(onbuy, t_, rn_, s_, p_, note)
            zeroed += 1
            tag = "" if s_ == sku else " [twin of the ordered SKU]"
            log.info("ZEROED %s %s (%s row %s): %s%s", s_, asin, t_.title, rn_, avail_text, tag)
    log.info("order guard done: %s checked, %s zeroed", len(hits), zeroed)


if __name__ == "__main__":
    main()
