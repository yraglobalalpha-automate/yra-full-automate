"""Price-drift audit (2026-09-17, wrong-priced order incident): compare
every live OnBuy listing against the sheet's Selling Price / Stock and
report drift - the dangerous class is a listing priced BELOW the sheet
(sells at a loss). Each drifted listing's updated_at is printed so the
writer can be identified. FIX=1 pushes the sheet's price and stock back
onto the drifted listings (batched by-SKU updates, 500 per call);
without it this is a pure report. Product tabs only (first + Amazon).

BOUNCE HANDLER (2026-12-04, two wrong orders in one night): a listing
OnBuy's by-SKU endpoints refuse ("SKU does not exist") stays sellable
while every zero and every price fix bounces off it - that is how a
held collision listing sold a 3D-printer page at 29.86. With FIX on,
the audit now also:
  1. pairs sheet rows that have no live listing with live listings on
     no sheet row, by a normalised SKU (case/space/comma/leading-zero
     insensitive, unambiguous both ways) - the corrupted-platform-SKU
     class of sku_aliases.py, discovered at runtime - and fixes those
     through the live string;
  2. for a fix that still bounces, DELETES the listing when it is
     dangerous (wrong-content held, sellable while the sheet says 0,
     or priced under the sheet), capped at BOUNCE_DELETE_MAX per run;
     protected SKUs are never deleted. Everything else is reported.
A deleted non-held listing's row recreates via reset_deleted_rows (the
run prints the exact SKUs). BOUNCE_HANDLER=0 turns the whole step off.
"""
import logging
import os
import time
from collections import Counter

import gspread
import requests
from oauth2client.service_account import ServiceAccountCredentials

import sheet_tabs
import json

from onbuy_client import BASE_URL, OnBuyClient
import held_skus
import listings_cache
import sync_switch
from retry_utils import RateLimitError, raise_for_status, with_retry

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

SHEET_NAME = "YRA_Full_Feed_Master"
STOCK_CAP = int(os.getenv("LISTING_STOCK_CAP") or "0")
PRICE_HOLD_MIN = float(os.getenv("PRICE_HOLD_MIN") or "0")
FIX = (os.getenv("FIX") or "0").strip().lower() in ("1", "yes", "true")
TOL = float(os.getenv("TOLERANCE") or "0.02")
BOUNCE = (os.getenv("BOUNCE_HANDLER") or "1").strip().lower() not in ("0", "no", "false", "off")
BOUNCE_DELETE_MAX = int(os.getenv("BOUNCE_DELETE_MAX") or "20")


def expected_stock(price, stock):
    """What the sync would push for this row: the listing cap, then the price hold."""
    if STOCK_CAP > 0 and stock > STOCK_CAP:
        stock = STOCK_CAP
    if PRICE_HOLD_MIN > 0 and price >= PRICE_HOLD_MIN:
        return 0
    return stock


def defended_prices(rows):
    """{sku: the price the Buy Box engine chose} from the BuyBox tab - ONLY the rows it really lowered (Action REPRICE).
    The tab lists every contested SKU; the HELD / NO-COST / CHEAPER-NOT-WINNING ones are not lowered on purpose, and
    skipping them left wrong prices on sale (2026-12-29, Kidoomi 985393454220: 170.28 live, 235.79 in the sheet).
    Row 1 is the header and row 2 the run summary."""
    head = [str(h).strip() for h in rows[0]] if rows else []
    if not {"SKU", "Action", "New Price"} <= set(head):
        return {}
    i_sku, i_act, i_new = head.index("SKU"), head.index("Action"), head.index("New Price")
    out = {}
    for row in rows[2:]:
        row = list(row) + [""] * (len(head) - len(row))
        sku = str(row[i_sku]).replace(",", "").strip()
        try:
            price = float(str(row[i_new]).replace(",", "").strip())
        except ValueError:
            continue
        if sku and str(row[i_act]).strip().upper() == "REPRICE":
            out[sku] = price
    return out


def is_defended(sku, live_price, defended):
    """Below the sheet on purpose: the engine lowered it, and it is not below what the engine chose."""
    return sku in defended and live_price >= defended[sku] - TOL


# {sku: the stock its row would sell} for the rows the dashboard's eBay / Amazon switch holds at 0 (sync_switch.py); filled by sheet_rows()
SWITCHED_OFF = {}


def sheet_rows():
    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    book = with_retry(lambda: gspread.authorize(creds).open(SHEET_NAME), what="sheet open", max_attempts=3)
    tabs = [sheet_tabs.product_sheet(book)]
    try:
        amz = book.worksheet("Amazon")
        if amz.title != tabs[0].title:
            tabs.append(amz)
    except gspread.exceptions.WorksheetNotFound:
        pass
    out, created = {}, {}
    switch = sync_switch.read()
    SWITCHED_OFF.clear()
    for tab in tabs:
        for idx, row in enumerate(tab.get_all_records()):
            sku = str(row.get("SKU") or "").replace(",", "").strip()
            if not sku:
                continue
            try:
                price = float(str(row.get("Selling Price (£)") or "").replace(",", "") or 0)
            except (TypeError, ValueError):
                price = 0.0
            try:
                stock = int(float(str(row.get("Stock") or "").replace(",", "") or 0))
            except (TypeError, ValueError):
                stock = 0
            # LISTING_STOCK_CAP (2026-12-12): the sync pushes min(sheet, cap), so the audit must
            # expect the SAME value - comparing against raw sheet stock made every capped
            # eBay-lane listing "drifted" and the fix pushed it back up each sweep (429 churn).
            # PRICE_HOLD_MIN (2026-12-18) rides the same clamp.
            stock = expected_stock(price, stock)
            off = sync_switch.holds(switch, tab.title, row.get("Supplier URL"), row.get("Last Checked Time"))
            if sku not in out or (sku in SWITCHED_OFF and not off):       # a SKU on both tabs: the sync that is on decides
                SWITCHED_OFF.pop(sku, None)
                if off:
                    SWITCHED_OFF[sku] = stock
                out[sku] = (price, stock, tab.title, idx + 2)
                created[sku] = str(row.get("OnBuy Product Created") or "").strip().upper() == "TRUE"
    defended = {}
    try:
        bb = book.worksheet("BuyBox")
        defended = defended_prices(with_retry(lambda: bb.get_all_values(), what="buybox tab", max_attempts=3))
    except gspread.exceptions.WorksheetNotFound:
        pass
    except Exception as exc:  # noqa: BLE001 - advisory, never fatal
        log.warning("BuyBox tab read failed (%s) - defended-SKU exclusion off", str(exc)[:100])
    return out, defended, created


def live_listings(onbuy):
    out, raw = {}, {}
    # One shared sweep per nightly job (see listings_cache.py).
    raw_items = listings_cache.load()
    fetched = raw_items is None
    if fetched:
        raw_items = []
    off = 0
    while fetched:
        def _pg(o=off):
            # Wait out OnBuy GET-quota 429s / transient 5xx instead of
            # dying mid-sweep (Arden nightly, 2026-09-20).
            for _try in range(6):
                r = onbuy._send("GET", f"{BASE_URL}/listings", what=f"listings page {o}",
                                params={"site_id": onbuy.site_id, "limit": 100, "offset": o}, timeout=60)
                if r.status_code in (429, 500, 502, 503) and _try < 5:
                    print(f"listings page: HTTP {r.status_code} - waiting 120s before retrying")
                    time.sleep(120)
                    continue
                r.raise_for_status()
                return r
        body = with_retry(_pg, what=f"listings page {off}", max_attempts=3).json()
        items = body.get("results") if isinstance(body, dict) else body
        if isinstance(items, list) and 0 <= len(items) < 100:
            # Short/empty page = possible transient glitch, not the end
            # (Makstore truncated sweep, 2026-09-23) - re-fetch once.
            _b2 = with_retry(_pg, what=f"listings page {off} (end confirm)", max_attempts=3).json()
            _i2 = _b2.get("results") if isinstance(_b2, dict) else _b2
            if isinstance(_i2, list) and len(_i2) > len(items):
                items = _i2
        if not isinstance(items, list) or not items:
            break
        raw_items.extend(items)
        if len(items) < 100 and not onbuy.more_listings(off, 100):
            break
        off += 100
    if fetched:
        listings_cache.save(raw_items)
    for it in raw_items:
        it = it or {}
        sku = str(it.get("sku") or "").strip()
        if not sku:
            continue
        try:
            price = float(it.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        try:
            stock = int(it.get("stock") or 0)
        except (TypeError, ValueError):
            stock = 0
        out[sku] = (price, stock, str(it.get("updated_at") or ""))
        raw[sku] = it
    return out, raw


def norm_sku(s):
    """Case-, space-, comma- and leading-zero-insensitive SKU form."""
    t = str(s or "").strip().upper().replace(" ", "").replace(",", "").lstrip("0")
    return t or str(s or "").strip()


def discover_aliases(sheet_skus, live_skus):
    """{sheet_sku: live_sku} for sheet rows with no live listing whose
    normalised SKU matches exactly one live listing on no sheet row -
    the corrupted-platform-SKU class (sku_aliases.py) found at runtime.
    Callers pass only CREATED sheet rows, so a never-created row can
    never be paired with (and repriced onto) someone else's listing.
    A pairing ambiguous on either side is dropped, exactly like the CSV."""
    live_set = set(live_skus)
    sheet_un = [s for s in sheet_skus if s not in live_set]
    sheet_set = set(sheet_skus)
    live_un = [s for s in live_skus if s not in sheet_set]
    cs = Counter(norm_sku(s) for s in sheet_un)
    cl = Counter(norm_sku(s) for s in live_un)
    first = {}
    for s in live_un:
        first.setdefault(norm_sku(s), s)
    out = {}
    for s in sheet_un:
        n = norm_sku(s)
        if cs[n] == 1 and cl.get(n) == 1 and first[n] != s:
            out[s] = first[n]
    return out


def bounce_action(sheet_entry, live_entry, held):
    """What to do about a listing whose by-SKU write was refused.
    -> (action, reason); action is 'delete', 'report' or 'ignore'."""
    if live_entry is None:
        return "ignore", "not live on OnBuy (stale sheet flag; nothing can oversell)"
    lp, lstock, upd = live_entry
    if held:
        return "delete", "wrong-content listing held at zero and the zero bounced"
    sp, sstock = sheet_entry[0], sheet_entry[1]
    if sstock == 0 and lstock > 0:
        return "delete", f"sheet says stock 0 but OnBuy still sells {lstock} (oversell risk)"
    if lstock > 0 and sp > 0 and lp < sp - TOL:
        return "delete", f"live {lp:.2f} under sheet {sp:.2f} and unfixable (sells at a loss)"
    return "report", "drifted but not dangerous (in stock, not underpriced)"


def _delete_listing(onbuy, sku):
    def _do():
        resp = onbuy._send("DELETE", f"{BASE_URL}/listings/by-sku",
                           what=f"onbuy delete_listing({sku})",
                           json={"site_id": onbuy.site_id, "skus": [sku]})
        log.info("DELETE %s raw response [%s]: %s", sku, resp.status_code, resp.text[:300])
        raise_for_status(resp, what=f"onbuy delete_listing({sku})")
        return resp
    with_retry(_do, what=f"onbuy delete_listing({sku})", max_attempts=2)


def handle_bounces(onbuy, failures, sheet, live_state, raw, wire, held, protected):
    """failures: [(sheet_sku, error)] from the FIX batches. live_state is the
    post-remap live map (sheet-keyed where an alias was discovered)."""
    bounced = [(s, e) for s, e in failures if "does not exist" in e.lower()]
    if not bounced:
        return
    log.info("BOUNCE HANDLER: %d of %d fix failures are 'SKU does not exist'", len(bounced), len(failures))
    counts = Counter()
    deleted, recreate, ticket = [], [], []
    for sku, err in bounced:
        w = wire.get(sku, sku)
        entry = live_state.get(sku)
        is_held = held_skus.is_held(sku, held) or held_skus.is_held(w, held)
        action, reason = bounce_action(sheet.get(sku, (0.0, 0, "", 0)), entry, is_held)
        if sku in SWITCHED_OFF and not is_held and SWITCHED_OFF[sku] > 0:
            # a pause must never cost a listing: it comes back when the sync is switched on again
            action, reason = "report", "its sync is switched off and OnBuy refused the zero - STILL ON SALE, take it off by hand"
        if action == "delete" and (held_skus.is_held(sku, protected) or held_skus.is_held(w, protected)):
            action, reason = "report", "protected SKU (protected_skus.txt) - never deleted"
        if action == "delete" and len(deleted) >= BOUNCE_DELETE_MAX:
            action, reason = "report", f"delete cap {BOUNCE_DELETE_MAX} reached - next sweep continues"
        if action != "delete":
            counts[action] += 1
            if action == "report":
                log.warning("  BOUNCE %s: %s", sku, reason)
            continue
        try:
            _delete_listing(onbuy, w)
        except Exception as exc:  # noqa: BLE001 - the unaddressable-even-to-DELETE class
            if w != sku:
                try:
                    _delete_listing(onbuy, sku)
                except Exception:  # noqa: BLE001
                    exc = exc
                else:
                    exc = None
            if exc is not None:
                rec = raw.get(w) or raw.get(sku) or {}
                ticket.append(sku)
                counts["undeletable"] += 1
                log.warning("  UNDELETABLE %s (ticket class): %s | opc %s listing %s | %s",
                            sku, reason, rec.get("opc", "?"), rec.get("product_listing_id", "?"),
                            str(exc)[:120])
                continue
        deleted.append(sku)
        counts["deleted"] += 1
        log.warning("  DELETED %s (%s): %s", sku, "wire " + w if w != sku else "by-sku", reason)
        if not is_held:
            recreate.append(sku)
    log.info("BOUNCE HANDLER done: %d deleted, %d undeletable (ticket), %d reported, %d not live",
             counts["deleted"], counts["undeletable"], counts["report"], counts["ignore"])
    if recreate:
        log.info("RECREATE these rows (listing deleted, row still wants to sell): "
                 "run reset_deleted_rows with RESET_SKUS=%s", ",".join(recreate))
    if ticket:
        log.info("TICKET list (refuse both update and delete by SKU): %s", ",".join(ticket))


def ask_for_retry():
    """OnBuy's 240 PUTs/hour limit resets on the clock hour (logs 2026-12-26: exactly 240 accepted, then
    429 until the next :00). Tell the workflow the sweep was cut short, so it books one more sweep for
    just after the reset instead of leaving sold-out listings on sale until the next sync
    (Kidoomi 2026-12-25: three products, ~2.5 h). Outside GitHub Actions this does nothing."""
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("sweep_retry=1\n")


def main():
    onbuy = OnBuyClient()
    if not onbuy.authenticate():
        raise SystemExit("OnBuy auth failed")
    sheet, defended, created = sheet_rows()
    try:
        live, raw = live_listings(onbuy)
    except requests.exceptions.HTTPError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", 0)
        if status in (429, 500, 502, 503):
            # OnBuy's GET quota/availability outlasted the pager's retries (a sync was
            # eating the budget). The next sweep retries soon - a skip, not a failure
            # (2026-12-19, same reasoning as the PUT-budget stop).
            log.warning("audit skipped: OnBuy listings page kept answering %s - the next sweep retries", status)
            return
        raise
    log.info("sheet rows with SKU: %d | live listings: %d", len(sheet), len(live))

    # Corrupted-SKU twins (the platform stored a different string than we sent):
    # compare and fix them through the live string instead of skipping them.
    wire = discover_aliases([s for s in sheet if created.get(s)], list(live))
    if wire:
        log.info("ALIASES DISCOVERED at runtime: %d listing(s) live under a corrupted SKU "
                 "(fixing via the live string; add stable ones to sku_aliases.csv)", len(wire))
        for t, o in list(wire.items())[:20]:
            log.info("  sheet %s -> live %r", t, o)
        for t, o in wire.items():
            live[t] = live.pop(o)

    # Listings that show ANOTHER product (hold_at_zero_skus.txt + what tonight's zero step found) never get the sheet's price/stock:
    # they are held at stock 0 (2026-10-05: such a listing was re-stocked by this very audit after the zero step and sold - a
    # wrong-item order). held_zero = those still showing stock; `live` no longer contains any held listing.
    held = held_skus.held_set()
    live_state = dict(live)
    held_zero, live = held_skus.split_held(live, sheet, held)
    log.info("HELD at stock 0 (OnBuy shows another product): %d still showing stock", len(held_zero))
    for sku, price, ls, tab, rn in held_zero[:40]:
        log.info("  HELD %s [%s row %d]: live stock %d, price %.2f", sku, tab, rn, ls, price)

    under, over, stock_off, under_def, switched = [], [], [], [], []
    for sku, (lp, lstock, upd) in live.items():
        if sku not in sheet:
            continue
        sp, sstock, tab, rown = sheet[sku]
        if sku in SWITCHED_OFF:
            # its sync is switched off: only the stock is touched, at the price it has now
            if lstock > 0:
                switched.append((sku, lp if lp > 0 else sp, lstock, tab, rown))
            continue
        if sp <= 0:
            continue
        if lp < sp - TOL:
            # A SKU the Buy Box engine lowered is below the sheet ON
            # PURPOSE (floor-protected - see buybox_defense.py). Fixing
            # its price would undo the defense, so it is reported
            # separately and only its stock is ever corrected.
            if is_defended(sku, lp, defended):
                under_def.append((sku, sp, lp, sstock, lstock, upd, tab, rown))
            else:
                under.append((sku, sp, lp, sstock, lstock, upd, tab, rown))
        elif lp > sp + TOL:
            over.append((sku, sp, lp, sstock, lstock, upd, tab, rown))
        elif lstock != sstock:
            stock_off.append((sku, sp, lp, sstock, lstock, upd, tab, rown))

    log.info("UNDERPRICED on OnBuy (listing below sheet): %d", len(under))
    for sku, sp, lp, ss, ls, upd, tab, rn in sorted(under, key=lambda x: x[1] - x[2], reverse=True)[:40]:
        log.info("  %s [%s row %d]: sheet %.2f vs LIVE %.2f (stock %d/%d) updated_at=%s",
                 sku, tab, rn, sp, lp, ss, ls, upd)
    log.info("below sheet but Buy Box-defended (intentional, price never fixed): %d", len(under_def))
    def_stock = [t for t in under_def if t[3] != t[4]]
    log.info("  of those, stock drifted (fixed at their own price): %d", len(def_stock))
    log.info("overpriced on OnBuy: %d", len(over))
    for sku, sp, lp, ss, ls, upd, tab, rn in over[:10]:
        log.info("  %s [%s row %d]: sheet %.2f vs LIVE %.2f updated_at=%s", sku, tab, rn, sp, lp, upd)
    log.info("price OK but stock drifted: %d", len(stock_off))
    # The dangerous class (2026-10-02, wrong order YRA SKU 175117835194): the sheet says 0 and OnBuy still
    # sells it. The oversell guard re-zeroes these inside every sync/backfill - this nightly count is its
    # report card (it should read 0); each line shows when OnBuy last touched the listing.
    risky = [t for t in under + over + stock_off + under_def if t[3] == 0 and t[4] > 0]
    log.info("SELLABLE ON ONBUY BUT SHEET SAYS OUT OF STOCK: %d", len(risky))
    for sku, sp, lp, ss, ls, upd, tab, rn in risky[:40]:
        log.info("  RISK %s [%s row %d]: sheet stock 0 vs LIVE stock %d, price %.2f, updated_at=%s", sku, tab, rn, ls, lp, upd)

    log.info("SYNC SWITCHED OFF: %d row(s) held at stock 0, %d of them still showing stock on OnBuy", len(SWITCHED_OFF), len(switched))

    if not FIX:
        log.info("REPORT ONLY - set FIX=1 to push the sheet's price/stock onto the drifted listings")
        return
    targets = under + over + stock_off + def_stock
    if not targets and not held_zero and not switched:
        log.info("nothing to fix")
        return
    log.info("FIX: pushing sheet price/stock onto %d listing(s), taking the stock off %d held listing(s)",
             len(targets), len(held_zero))
    payload = [(sku, sp, ss) for sku, sp, lp, ss, ls, upd, tab, rn in under + over + stock_off]
    payload += [(sku, lp, ss) for sku, sp, lp, ss, ls, upd, tab, rn in def_stock]
    payload += [(sku, price, 0) for sku, price, ls, tab, rn in held_zero]
    payload = [(sku, price, 0) for sku, price, ls, tab, rn in switched] + payload
    fixed = failed = 0
    failures = []
    for c in range(0, len(payload), 500):
        chunk = payload[c:c + 500]
        try:
            results = onbuy.update_listings_by_sku_batch(
                [(wire.get(sku, sku), p, s) for sku, p, s in chunk])
        except RateLimitError:
            # OnBuy's 240 PUTs/hour budget is spent (the sync ahead of us used it). The rows
            # still drifted are re-found and pushed by the next sweep, so stop cleanly instead
            # of failing the run (2026-12-18, after three days of red 429 audits).
            log.warning("FIX stopped: OnBuy PUT budget exhausted - %d row(s) left for the next sweep",
                        len(payload) - c)
            ask_for_retry()
            break

        outcome = {str((r or {}).get("sku") or "").strip(): str((r or {}).get("error") or "").strip()
                   for r in results or []}
        for sku, _p, _s in chunk:
            err = outcome.get(wire.get(sku, sku), "no answer")
            if err:
                failed += 1
                failures.append((sku, err))
                log.warning("  FIX failed %s: %s", sku, err[:120])
            else:
                fixed += 1
    log.info("FIX done: %d corrected, %d failed", fixed, failed)
    if BOUNCE and failures:
        protected = held_skus.load_skus(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                     held_skus.PROTECTED_FILE))
        handle_bounces(onbuy, failures, sheet, live_state, raw, wire, held, protected)


if __name__ == "__main__":
    main()
