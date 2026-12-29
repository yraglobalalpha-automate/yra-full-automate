"""A sync switched off on the dashboard has its products at stock 0 on OnBuy, and gets them back safely (2026-12-29)."""
import pathlib
from datetime import datetime

import pytest
import yaml

import audit_price_drift as audit
import sync_switch as sw

EBAY, AMZ, ALI = "https://www.ebay.co.uk/itm/1", "https://www.amazon.co.uk/dp/B0", "https://www.aliexpress.com/item/1.html"
WF = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"


class Tab:
    def __init__(self, title, rows):
        self.title, self.rows = title, rows

    def get_all_records(self):
        return self.rows


def row(sku, stock=2, url=EBAY, checked="2026-12-29 10:00:00", price=20):
    return {"SKU": sku, "Stock": stock, "Selling Price (£)": price, "Supplier URL": url, "Last Checked Time": checked, "OnBuy Product Created": "TRUE"}


@pytest.fixture
def run(monkeypatch):
    """run(setting, main rows, amazon rows, live) -> what the sweep sent to OnBuy."""
    def go(setting, main, amazon, live, refuse=(), fix=True):
        class Book:
            def worksheet(self, name):
                if name == "Amazon":
                    return Tab("Amazon", amazon)
                raise audit.gspread.exceptions.WorksheetNotFound(name)

        class OnBuy:
            sent, deleted = [], []

            def authenticate(self):
                return True

            def update_listings_by_sku_batch(self, items):
                self.sent += items
                return [{"sku": i[0], "error": "SKU does not exist" if i[0] in refuse else ""} for i in items]

        class Auth:
            def open(self, name):
                return Book()
        onbuy = OnBuy()
        onbuy.sent, onbuy.deleted = [], []
        monkeypatch.setenv("SYNC_SWITCH", setting)
        monkeypatch.setenv("GOOGLE_CREDENTIALS", "{}")
        monkeypatch.setattr(audit.ServiceAccountCredentials, "from_json_keyfile_dict", lambda *a, **k: None)
        monkeypatch.setattr(audit.gspread, "authorize", lambda c: Auth())
        monkeypatch.setattr(audit.sheet_tabs, "product_sheet", lambda book: Tab("Sheet1", main))
        monkeypatch.setattr(audit, "OnBuyClient", lambda: onbuy)
        monkeypatch.setattr(audit, "live_listings", lambda o: ({s: (p, n, "t") for s, (p, n) in live.items()}, {}))
        monkeypatch.setattr(audit.held_skus, "held_set", lambda *a, **k: set())
        monkeypatch.setattr(audit, "_delete_listing", lambda o, sku: onbuy.deleted.append(sku))
        monkeypatch.setattr(audit, "FIX", fix)
        monkeypatch.setattr(audit, "STOCK_CAP", 2)
        monkeypatch.setattr(audit.time, "sleep", lambda s: None)
        audit.main()
        return onbuy
    yield go
    audit.SWITCHED_OFF.clear()


def test_off_takes_only_that_syncs_products_to_zero_at_the_price_they_have(run):
    main = [row("e1"), row("e2", stock=0), row("e3", price=50), row("ali", url=ALI), row("bare", url=""), row("free", price="")]
    live = {"e1": (20.0, 2), "e2": (20.0, 0), "e3": (30.0, 2), "ali": (20.0, 2), "bare": (20.0, 2), "a1": (20.0, 2), "free": (9.0, 1), "stranger": (5.0, 3)}
    assert sorted(run("ebay=off", main, [row("a1", url=AMZ)], live).sent) == [("e1", 20.0, 0), ("e3", 30.0, 0), ("free", 9.0, 0)]
    assert sorted(run("amazon=off", main, [row("a1", url=AMZ)], live).sent) == [("a1", 20.0, 0), ("e3", 50.0, 2)]    # eBay goes on as before: price fixed


def test_nothing_switched_is_the_sweep_as_it_was(run):
    for setting in ("", "nonsense", "etsy=off", "ebay=maybe"):
        assert run(setting, [row("e1"), row("e2", stock=0)], [], {"e1": (20.0, 2), "e2": (20.0, 1)}).sent == [("e2", 20.0, 0)], setting


def test_a_report_only_run_sends_nothing(run):
    assert run("ebay=off", [row("e1")], [], {"e1": (20.0, 2)}, fix=False).sent == []


def test_on_again_brings_back_only_what_was_checked_lately(run):
    main = [row("fresh", checked="2027-01-10 08:00:00"), row("day", checked="2027-01-09 10:00:00"), row("old", checked="2026-12-29 10:00:00"), row("never", checked=""), row("odd", checked="soon")]
    live = {r["SKU"]: (20.0, 0) for r in main}
    assert run("ebay=2027-01-10T09:00", main, [], live).sent == [("fresh", 20.0, 2), ("day", 20.0, 2)]
    live["old"] = (20.0, 2)                                       # somebody put stock on it: back to 0 until it is checked
    assert ("old", 20.0, 0) in run("ebay=2027-01-10T09:00", main, [], live).sent


def test_a_refused_zero_is_reported_and_never_deletes_the_listing(run):
    assert run("ebay=off", [row("e1")], [], {"e1": (20.0, 2)}, refuse=["e1"]).deleted == []
    assert run("ebay=off", [row("e1", stock=0)], [], {"e1": (20.0, 2)}, refuse=["e1"]).deleted == ["e1"]     # sold out anyway: the old rule
    assert run("", [row("e1", stock=0)], [], {"e1": (20.0, 2)}, refuse=["e1"]).deleted == ["e1"]


def test_a_sku_on_both_tabs_follows_the_sync_that_is_on(run):
    both = {"x": (20.0, 2)}
    assert run("ebay=off", [row("x")], [row("x", url=AMZ)], both).sent == []
    assert run("amazon=off", [row("x")], [row("x", url=AMZ)], both).sent == []
    assert run("ebay=off amazon=off", [row("x")], [row("x", url=AMZ)], both).sent == [("x", 20.0, 0)]


def test_the_setting_reads_both_syncs():
    assert sw.read("ebay=off amazon=2026-12-30T09:15") == {"ebay": "off", "amazon": datetime(2026, 12, 30, 9, 15)}
    assert sw.read("") == {} and sw.read(None) is not None


def test_the_job_of_the_switch_and_every_other_sweep_know_the_setting():
    seen = set()
    for path in WF.glob("*.yml"):
        for job in (yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}).values():
            for step in job.get("steps") or []:
                if "audit_price_drift.py" in str(step.get("run") or ""):
                    seen.add(path.name)
                    assert step["env"].get("SYNC_SWITCH") == "${{ vars.SYNC_SWITCH }}", path.name
    assert {"switch_ebay.yml", "switch_amazon.yml", "audit_price_drift.yml", "nightly_reconcile.yml"} <= seen
    for name in ("switch_ebay.yml", "switch_amazon.yml"):
        doc = yaml.safe_load((WF / name).read_text(encoding="utf-8"))
        step = next(s for s in doc["jobs"]["switch"]["steps"] if "audit_price_drift.py" in str(s.get("run") or ""))
        assert step["env"]["FIX"] == "1" and step["id"] == "audit" and doc["concurrency"]["group"] == "onbuy-api"
