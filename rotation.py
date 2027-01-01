"""Re-check order for the sync batch: age x risk weight (2026-10-01).

Why this replaced the "low-stock lane" (2026-09-22): the lane gave 70% of
every batch to rows with 1-5 units left, ordered by stock level first. At
YRA that meant the 585 rows with 1-4 units were re-checked on EVERY run
(~half the daily eBay budget) while the 3,922 rows sitting at stock = 5 -
the pipeline's default when eBay shows no exact count - fell out of the
lane's tail and shared the leftover slots: median age 55h, worst 125h, and
a wrong order landed on a product that went out of stock days earlier.

A row is now picked when age_hours x weight is highest, so a row's re-check
FREQUENCY is proportional to its weight and nothing starves: a stale
default-stock row eventually outranks a freshly checked 1-unit row. The
weights encode urgency: an out-of-stock row ranks HIGHEST (2026-12-03, the
user: a restock must go back on sale first; ROTATION_OOS_WEIGHT tunes it, 0.3
restores the old cannot-oversell setting), then the fewer units left the
riskier, and a row waiting on a human that is not live on OnBuy cannot sell
at all. A LIVE flagged row keeps a normal
weight - it is on sale, and a frozen duplicate can no longer be zeroed by
anything else. Rows older than MAX_AGE_HOURS jump the queue (a hard cap on
staleness whatever the weights say), and a never-checked row outranks all.

Pure functions (no Sheet/OnBuy access) so the ordering is unit-tested.
"""
import os
import re

# Relative re-check frequency by the sheet's Stock cell.
WEIGHT_BY_STOCK = {1: 2.0, 2: 1.8, 3: 1.6, 4: 1.4, 5: 1.0}
WEIGHT_STOCK_6_TO_10 = 0.85
WEIGHT_STOCK_OVER_10 = 0.7
WEIGHT_OUT_OF_STOCK = float(os.getenv("ROTATION_OOS_WEIGHT") or "2.5")   # top priority: a restock must go back on sale first (user 2026-12-03); 0.3 = the old cannot-oversell setting
WEIGHT_NEEDS_HUMAN = 0.25      # flagged and not live: only a person can move it on
WEIGHT_WAITING = 1.0           # not listed yet, waiting for the supplier to have it
MAX_AGE_HOURS = float(os.getenv("ROTATION_MAX_AGE_HOURS") or "72")

# Risk tiering by SOURCE (2026-12-14, boss-approved): the stock cap pinned most
# in-stock Amazon rows at Stock 2, so the Stock cell no longer separates a safe
# source from one about to die. The Amazon columns do: a row sourced from the
# lowest-New pool (no Buy Box backing), one whose page showed a low "N left"
# count, or one that was temp-OOS re-checks RISKY-often; a row Amazon itself
# ships with no low count is the stable class and can wait longest. eBay-lane
# rows have no Amazon columns and keep the stock weights unchanged.
WEIGHT_RISKY_SOURCE = float(os.getenv("ROTATION_RISKY_WEIGHT") or "4.0")
WEIGHT_SAFE_SOURCE = float(os.getenv("ROTATION_SAFE_WEIGHT") or "0.6")
RISK_STOCK = int(os.getenv("ROTATION_RISK_STOCK") or "15")   # a known "N left" under this = risky

_LEFT_RE = re.compile(r"\((?:Buy Box, |Amazon, )?(\d+) left\)")

_HUMAN_PREFIXES = ("Failed", "BRAND BLOCKED", "Skipped")
# These skips are retried by the pipeline itself and wait for the SUPPLIER, not for a person (2027-01-01: 487 Ardwick rows
# with no Amazon offer sat unread for 10 days behind the 0.25 weight).
_SUPPLIER_WAIT_PREFIXES = ("Skipped: no buyable offer", "Skipped: only ")
_GUARANTEE_BONUS = 1e9  # lifts a row past every weighted score; oldest first among them


def sheet_stock(row):
    """The Stock cell as an int, -1 when blank/unreadable (never fetched)."""
    try:
        return int(float(str(row.get("Stock") if row.get("Stock") is not None else "").replace(",", "").strip()))
    except (TypeError, ValueError):
        return -1


def is_live(row):
    return str(row.get("OnBuy Product Created") or "").strip().upper() == "TRUE"


def waiting_on_supplier(row):
    return str(row.get("Sync Status") or "").strip().startswith(_SUPPLIER_WAIT_PREFIXES)


def needs_human(row):
    return str(row.get("Sync Status") or "").strip().startswith(_HUMAN_PREFIXES) and not waiting_on_supplier(row)


def amazon_risk(row):
    """'risky' | 'safe' | '' from the row's Amazon columns ('' = no signal / eBay row).

    risky: the page showed a known quantity under RISK_STOCK, the source is the
    lowest-New pool ("In stock (3rd party)"), or the row is temp-OOS flagged.
    safe: Amazon itself ships it and no low count is known."""
    avail = str(row.get("Amazon Availability") or "")
    seller = str(row.get("Amazon Seller") or "").strip()
    if not avail and not seller:
        return ""
    if str(row.get("Temp Out of Stock") or "").strip().upper() in ("YES", "TRUE"):
        return "risky"
    m = _LEFT_RE.search(avail)
    if m and int(m.group(1)) < RISK_STOCK:
        return "risky"
    if "(3rd party)" in avail:
        return "risky"
    if seller == "Amazon":
        return "safe"
    return ""


def row_weight(row):
    if needs_human(row) and not is_live(row):
        return WEIGHT_NEEDS_HUMAN
    if waiting_on_supplier(row) and not is_live(row):
        return WEIGHT_WAITING
    stock = sheet_stock(row)
    if stock < 0:
        return 1.0                       # never fetched: its (huge) age decides
    if stock == 0:
        return WEIGHT_OUT_OF_STOCK
    risk = amazon_risk(row)
    if risk == "risky":
        return WEIGHT_RISKY_SOURCE
    if risk == "safe":
        return WEIGHT_SAFE_SOURCE
    if stock <= 5:
        return WEIGHT_BY_STOCK[stock]
    return WEIGHT_STOCK_6_TO_10 if stock <= 10 else WEIGHT_STOCK_OVER_10


def rotation_order(processable, now, parse_time, max_age_hours=None):
    """[(idx, row), ...] -> the same tuples, most urgent first.

    `now` and every "Last Checked Time" are naive Pakistan wall clock;
    `parse_time` maps a blank/invalid cell to a date far in the past, which
    makes a never-checked row the oldest of all."""
    cap = MAX_AGE_HOURS if max_age_hours is None else max_age_hours
    scored = []
    for pos, item in enumerate(processable):
        row = item[1]
        age = max(0.0, (now - parse_time(row.get("Last Checked Time", ""))).total_seconds() / 3600.0)
        score = age * row_weight(row)
        if cap and age > cap and sheet_stock(row) > 0 and not (needs_human(row) and not is_live(row)):
            score += _GUARANTEE_BONUS + age
        scored.append((score, pos, item))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [t[2] for t in scored]


def reference_time(stamps, skip=100):
    """When the previous REAL batch ended, for sizing the next one: the
    `skip`-th newest Last Checked Time (None when there are no stamps).

    The batch is sized from the time since the last run, measured on the
    sheet itself. Using the single newest stamp let any small manual or
    targeted run (a Run-button click, a rows= repair, a smoke test) reset
    that clock, so the next scheduled run - perhaps six hours after the last
    real batch - sized itself for the few minutes since the manual one and
    left most of the day's eBay allowance unspent. A run that touched fewer
    than `skip` rows is now invisible; every real batch is larger."""
    ordered = sorted(stamps, reverse=True)
    if not ordered:
        return None
    return ordered[min(len(ordered), skip) - 1]


def split_no_sku(processable):
    """([(idx, row)] that have a SKU, [(idx, row)] that do not).

    The sync loop skips a row with no SKU only AFTER fetching it from the
    supplier and never stamps its Last Checked Time, so such a row kept the
    oldest slot of every batch and cost an eBay call per run (Arden
    2026-10-01: 182 rows = 23% of each batch). Under an age-based order it
    would rank first for ever. The SKU is entered by hand, so these rows wait
    outside the batch until one is."""
    kept, dropped = [], []
    for item in processable:
        (kept if str(item[1].get("SKU") or "").strip() else dropped).append(item)
    return kept, dropped


def describe(processable):
    """Counts for the run log: (live in stock, out of stock, waiting on a human)."""
    live_in_stock = sum(1 for _i, r in processable if is_live(r) and sheet_stock(r) > 0)
    oos = sum(1 for _i, r in processable if sheet_stock(r) == 0)
    human = sum(1 for _i, r in processable if needs_human(r) and not is_live(r))
    return live_in_stock, oos, human
