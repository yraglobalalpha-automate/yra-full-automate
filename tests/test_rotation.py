"""Risk-weighted re-check order (2026-10-01): low stock is checked more
often, but nothing starves, and flagged LIVE rows are never deprioritised."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rotation

NOW = datetime(2026, 10, 1, 12, 0, 0)
FMT = "%Y-%m-%d %H:%M:%S"


def parse_time(v):
    try:
        return datetime.strptime(str(v).strip(), FMT)
    except (TypeError, ValueError):
        return datetime(2000, 1, 1)


def row(stock, age_h, sync="Synced", created="TRUE"):
    ts = "" if age_h is None else (NOW - timedelta(hours=age_h)).strftime(FMT)
    return {"Stock": stock, "Last Checked Time": ts, "Sync Status": sync, "OnBuy Product Created": created}


def order(rows, **kw):
    items = list(enumerate(rows))
    return [i for i, _r in rotation.rotation_order(items, NOW, parse_time, **kw)]


def test_low_stock_outranks_default_stock_at_equal_age():
    assert order([row(5, 20), row(1, 20), row(3, 20)]) == [1, 2, 0]


def test_a_stale_default_stock_row_outranks_a_fresh_one_unit_row():
    # no starvation: a 1-unit row checked 10h ago (score 20) vs a stock-5 row unchecked for 60h (score 60)
    assert order([row(1, 10), row(5, 60)])[0] == 1


def test_out_of_stock_rows_jump_the_queue():
    # a restock must go back on sale first (2026-12-03): at equal age 0 units outranks everything
    assert order([row(0, 20), row(1, 20), row(5, 20)]) == [0, 1, 2]
    # ... but nothing starves: a fresh out-of-stock row (score 25) waits behind a long-unchecked stock-5 row (score 60)
    assert order([row(0, 10), row(5, 60)])[0] == 1


def test_needs_human_row_that_is_not_live_is_deprioritised():
    dup = row(5, 40, sync="Failed: supplier link already used on row 5 (Sheet1)", created="")
    normal = row(5, 20)
    assert order([dup, normal])[0] == 1


def test_live_frozen_row_keeps_a_normal_weight():
    # a frozen duplicate that is LIVE on OnBuy is on sale - it must not be starved
    live_dup = row(5, 40, sync="Failed: supplier link already used on row 5 (Sheet1)", created="TRUE")
    normal = row(5, 20)
    assert order([live_dup, normal])[0] == 0


def test_never_checked_row_comes_first():
    assert order([row(1, 5), row(5, None)])[0] == 1


def test_rows_past_the_max_age_jump_the_queue():
    old = row(7, 80)                                   # 6-10 band, weight 0.85 -> score 68
    busy = row(1, 36)                                  # weight 2.0 -> score 72, beats it unless the cap applies
    assert order([old, busy], max_age_hours=0)[0] == 1     # without the guarantee the busier row wins
    assert order([old, busy], max_age_hours=72)[0] == 0    # with it, the >72h row goes first


def test_steady_state_has_bounded_staleness():
    """40% capacity per run, mixed stock levels: no row may drift past a bound."""
    stocks = [1] * 10 + [2] * 10 + [5] * 60 + [8] * 20
    ages = [float(i % 7) for i in range(len(stocks))]
    rows = [row(s, a) for s, a in zip(stocks, ages)]
    cap = 40
    worst = 0.0
    for step in range(60):                              # each step = 1 hour
        items = list(enumerate(rows))
        picked = [i for i, _r in rotation.rotation_order(items, NOW, parse_time, max_age_hours=0)][:cap]
        for i in range(len(rows)):
            if i in picked:
                rows[i]["Last Checked Time"] = NOW.strftime(FMT)
            else:
                prev = parse_time(rows[i]["Last Checked Time"])
                rows[i]["Last Checked Time"] = (prev - timedelta(hours=1)).strftime(FMT)
        if step > 30:
            worst = max(worst, max((NOW - parse_time(r["Last Checked Time"])).total_seconds() / 3600 for r in rows))
    assert worst < 9, f"a row went {worst}h without a check at 40% capacity"


def test_reference_time_ignores_a_small_manual_run():
    last_batch_end = datetime(2026, 10, 2, 0, 0)
    stamps = [last_batch_end - timedelta(minutes=i) for i in range(300)]   # the real batch
    smoke = [last_batch_end + timedelta(hours=5)] * 3                      # 3 rows a manual run touched
    assert rotation.reference_time(stamps + smoke) <= last_batch_end
    assert rotation.reference_time(stamps) == last_batch_end - timedelta(minutes=99)


def test_reference_time_small_sheets_and_empty():
    t1, t2 = datetime(2026, 10, 2, 9), datetime(2026, 10, 2, 3)
    assert rotation.reference_time([t1, t2]) == t2          # fewer rows than `skip`: the oldest stamp
    assert rotation.reference_time([]) is None


def test_rows_without_a_sku_are_split_out_of_the_batch():
    rows = [{"SKU": "123"}, {"SKU": ""}, {"SKU": "  "}, {}, {"SKU": 456}, {"SKU": None}]
    kept, dropped = rotation.split_no_sku(list(enumerate(rows)))
    assert [i for i, _r in kept] == [0, 4]
    assert [i for i, _r in dropped] == [1, 2, 3, 5]


def test_describe_counts():
    items = list(enumerate([row(3, 1), row(0, 1), row(5, 1, sync="BRAND BLOCKED (x)", created="")]))
    assert rotation.describe(items) == (1, 1, 1)


# --- risk tiering by source (2026-12-14) ---

def test_risky_third_party_source_outweighs_stock():
    row = {"Stock": "2", "Amazon Availability": "In stock (3rd party)", "Amazon Seller": "3rd party (lowest New)"}
    assert rotation.row_weight(row) == rotation.WEIGHT_RISKY_SOURCE


def test_risky_low_left_count_in_buybox_text():
    row = {"Stock": "2", "Amazon Availability": "In stock (Buy Box, 9 left)", "Amazon Seller": "3rd party (Buy Box)"}
    assert rotation.row_weight(row) == rotation.WEIGHT_RISKY_SOURCE


def test_amazon_own_low_left_count_is_risky():
    row = {"Stock": "2", "Amazon Availability": "In stock (Amazon, 9 left)", "Amazon Seller": "Amazon"}
    assert rotation.row_weight(row) == rotation.WEIGHT_RISKY_SOURCE


def test_amazon_own_high_left_count_is_safe():
    row = {"Stock": "2", "Amazon Availability": "In stock (Amazon, 40 left)", "Amazon Seller": "Amazon"}
    assert rotation.row_weight(row) == rotation.WEIGHT_SAFE_SOURCE


def test_amazon_own_no_count_is_safe():
    row = {"Stock": "2", "Amazon Availability": "In stock", "Amazon Seller": "Amazon"}
    assert rotation.row_weight(row) == rotation.WEIGHT_SAFE_SOURCE


def test_temp_oos_flag_is_risky():
    row = {"Stock": "2", "Amazon Availability": "In stock (Buy Box)", "Amazon Seller": "3rd party (Buy Box)",
           "Temp Out of Stock": "YES"}
    assert rotation.row_weight(row) == rotation.WEIGHT_RISKY_SOURCE


def test_buybox_third_party_no_count_keeps_stock_weight():
    row = {"Stock": "2", "Amazon Availability": "In stock (Buy Box)", "Amazon Seller": "3rd party (Buy Box)"}
    assert rotation.row_weight(row) == rotation.WEIGHT_BY_STOCK[2]


def test_ebay_row_without_amazon_columns_keeps_stock_weight():
    row = {"Stock": "3"}
    assert rotation.row_weight(row) == rotation.WEIGHT_BY_STOCK[3]


def test_oos_still_outranks_risk_columns():
    row = {"Stock": "0", "Amazon Availability": "In stock (3rd party)"}
    assert rotation.row_weight(row) == rotation.WEIGHT_OUT_OF_STOCK


def test_a_product_waiting_for_the_supplier_is_not_treated_as_needing_a_person():
    for sync in ("Skipped: no buyable offer visible on Amazon right now - retried automatically every run",
                 "Skipped: only 2 left on eBay - listed by itself when more arrive"):
        waiting = row(0, 40, sync=sync, created="")
        assert not rotation.needs_human(waiting) and rotation.row_weight(waiting) == rotation.WEIGHT_WAITING
    dead = row(0, 40, sync="Skipped: eBay listing unavailable - replace or remove the link", created="")
    assert rotation.needs_human(dead) and rotation.row_weight(dead) == rotation.WEIGHT_NEEDS_HUMAN
