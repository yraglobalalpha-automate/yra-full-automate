"""The eBay / Amazon switch of the dashboard (2026-12-29): a sync that is switched off has its products at stock 0 on OnBuy.

Nobody checks the suppliers of a switched-off sync, so leaving its products on sale sells things that ran out. The dashboard
writes the setting SYNC_SWITCH; the price/stock sweep (audit_price_drift.py) reads it here and expects stock 0 for those rows.
The SHEET keeps its own numbers: a 0 written there would make purge_dead_rows.py delete the rows.

SYNC_SWITCH, one word per sync that was ever switched ('' = none):
  ebay=off                       the main tab's eBay / Amazon-link rows are held at 0
  amazon=2026-12-30T09:15        on again since then (Pakistan time, like the sheet). A row whose last supplier check is more
                                 than FRESH_HOURS older than that stays at 0 until the sync has looked at it again.
Rows without an eBay or Amazon link (AliExpress, no link) are not part of either sync and are left alone.
"""
import logging
import os
from datetime import datetime, timedelta

log = logging.getLogger(__name__)
SYNCS = ("ebay", "amazon")
FRESH_HOURS = 24


def parse_time(text):
    """A sheet cell or a setting -> a time without a zone (Pakistan wall clock), or None."""
    text = str(text or "").strip().replace(" ", "T")[:19]
    for form in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text, form)
        except ValueError:
            continue
    return None


def read(text=None):
    """{sync: 'off' or the time it was switched on again}. A word nobody understands is ignored, loudly."""
    out = {}
    for word in str(os.getenv("SYNC_SWITCH") if text is None else text or "").split():
        name, _, value = word.partition("=")
        when = "off" if value == "off" else parse_time(value)
        if name in SYNCS and when:
            out[name] = when
        else:
            log.warning("SYNC_SWITCH: %r is not understood and was ignored", word)
    return out


def sync_of(tab_title, url):
    """The sync that looks after this row, or None when neither does."""
    u = str(url or "").strip().lower()
    if not ("/itm/" in u or "ebay." in u or "amazon." in u or "/dp/" in u or "amzn." in u):
        return None
    return "amazon" if tab_title == "Amazon" else "ebay"


def holds(state, tab_title, url, checked):
    """Must this row be at stock 0 on OnBuy because of the switch?"""
    when = state.get(sync_of(tab_title, url)) if state else None
    if when is None:
        return False
    if when == "off":
        return True
    seen = parse_time(checked)
    return seen is None or seen < when - timedelta(hours=FRESH_HOURS)
