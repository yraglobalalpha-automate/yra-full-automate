"""Is eBay's "calls left today" figure believable? (2026-12-30)

eBay's day starts at midnight in Los Angeles (1 PM in Pakistan, 12 noon in summer). On 30 December the new day started, the Browse API answered every
call, but the counter kept yesterday's leftovers (0 to 260) for hours on all five stores - so every sync cut its batch to nothing and no eBay stock or
price was looked at. The sheet knows better: a row's Last Checked Time says whether it was fetched since the day started.

believable_remaining() returns eBay's figure unless it claims far more calls today than the sheet and the clock explain; then the day's budget less our own
count. The sheet keeps only a row's LAST check, so once every row was looked at the count stands still: the budget is spread over the day, and the calls the
clock explains are the second measure. (First version: it believed eBay as soon as 9 of 10 rows were checked, which stopped Kidoomi for the rest of the day.)
A wrong guess costs nothing: a refused fetch leaves its row untouched and the sync stops after 20 refusals in a row."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

LIMIT = 5000
CALLS_PER_ROW = 1.25                                           # a listing with variations takes two calls; Kidoomi measured 1.19 per row
SLACK = 1000                                                   # probes, purge checks and re-checked rows the sheet does not show


def day_start(now):
    """The start of eBay's current day, in the zone of `now` (an aware time)."""
    there = now.astimezone(ZoneInfo("America/Los_Angeles"))
    return there.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(now.tzinfo)


def believable_remaining(remaining, checked, now, budget):
    """(calls left to plan with, why the figure was replaced or ""). checked = the Last Checked Time of every eBay row, naive in the zone of `now`."""
    if remaining is None:
        return None, ""
    start = day_start(now).replace(tzinfo=None)
    soon = now.replace(tzinfo=None) + timedelta(minutes=5)     # a stamp from the future is a typing mistake, not a check
    own = sum(1 for t in checked if start <= t <= soon)
    claimed = LIMIT - remaining
    used = own * CALLS_PER_ROW
    if own >= 0.9 * len(checked):                              # the whole sheet was looked at: from here on only the clock tells how much more went
        used = max(used, budget * (now - day_start(now)).total_seconds() / 86400)
    if not checked or claimed <= used + SLACK:
        return remaining, ""
    mine = max(remaining, budget - int(used))
    return mine, f"eBay says {claimed} call(s) used since {start:%H:%M}, the sheet shows {own} row(s) checked"
