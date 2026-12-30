"""eBay's counter kept yesterday's leftovers after the day started (30 Dec 2026): the syncs must go on, and a real shortage must still be believed."""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import ebay_quota

PK = ZoneInfo("Asia/Karachi")
NOW = datetime(2026, 12, 30, 14, 17, tzinfo=PK)
OLD, TODAY = datetime(2026, 12, 30, 5, 0), datetime(2026, 12, 30, 13, 30)


def left(remaining, checked, now=NOW):
    return ebay_quota.believable_remaining(remaining, checked, now, 4800)


def test_the_day_starts_at_midnight_in_los_angeles_winter_and_summer():
    assert ebay_quota.day_start(NOW) == datetime(2026, 12, 30, 13, 0, tzinfo=PK)
    assert ebay_quota.day_start(NOW.replace(hour=12)) == datetime(2026, 12, 29, 13, 0, tzinfo=PK)
    assert ebay_quota.day_start(datetime(2026, 7, 1, 14, 0, tzinfo=PK)) == datetime(2026, 7, 1, 12, 0, tzinfo=PK)


def test_yesterdays_leftovers_are_not_believed():
    calls, why = left(140, [OLD] * 10000)
    assert calls == 4800 and "0 row(s) checked" in why
    assert left(0, [OLD] * 2000 + [TODAY] * 400)[0] == 4300


def test_a_day_that_is_really_used_up_is_believed():
    before = datetime(2026, 12, 31, 9, 0, tzinfo=PK)
    assert left(140, [OLD] * 6000 + [TODAY] * 4000, before) == (140, "")
    assert left(140, [TODAY] * 1200 + [OLD] * 50, before) == (140, "")      # a small store went round its whole sheet


def test_a_fitting_figure_an_unreadable_one_and_stamps_from_the_future():
    assert left(4590, [OLD] * 9000 + [TODAY] * 400) == (4590, "") and left(None, [OLD]) == (None, "") and left(5000, []) == (5000, "")
    assert left(140, [OLD] * 5000 + [datetime(2027, 1, 5)] * 4000)[0] == 4800


def test_our_own_count_never_gives_more_than_the_budget_nor_less_than_ebay():
    assert left(140, [OLD] * 9000 + [TODAY] * 1900) == (2425, left(140, [OLD] * 9000 + [TODAY] * 1900)[1])
    assert all(left(r, [OLD] * 9000 + [TODAY] * n)[0] >= r and left(r, [OLD] * 9000 + [TODAY] * n)[0] <= max(r, 4800) for r in (0, 140, 900, 3000, 5000) for n in (0, 400, 1500, 4000))


def test_the_sync_uses_it():
    text = (Path(__file__).resolve().parents[1] / "generate_xml.py").read_text(encoding="utf-8")
    assert text.index("_eb_left = ebay_calls_remaining(token)") < text.index("ebay_quota.believable_remaining(") < text.index("_eb_allowed = max(0")
