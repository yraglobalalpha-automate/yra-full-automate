"""The deletion reconciler's circuit breaker (2026-10-01). Replays the
2026-09-30 incident: a broken sheet read made ~5,000 of ~5,800 created
listings look deleted, and the reconciler zeroed their stock and queued
them for deletion. It must now refuse - changing nothing - and still do its
normal small jobs."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import deletion_reconciler as dr


def test_breaker_thresholds():
    t = dr.mass_action_tripped
    assert t(5055, 5816, 300, 0.10, False)        # the incident
    assert not t(40, 5816, 300, 0.10, False)      # ordinary churn
    assert not t(500, 5816, 300, 0.10, False)     # big count, but under 10% of the registry
    assert t(600, 5816, 300, 0.10, False)         # big count and over 10%
    assert not t(80, 100, 300, 0.10, False)       # small registry: count floor protects it
    assert not t(5055, 5816, 300, 0.10, True)     # deliberate mass cleanup (DELIST_ALLOW_MASS)
    assert not t(10, 0, 300, 0.10, False)         # no registry


class FakeOnBuy:
    site_id = 1

    def __init__(self):
        self.updates = []
        self.sends = []

    def update_listings_by_sku_batch(self, chunk):
        self.updates.append(list(chunk))
        return [{"sku": s} for s, _p, _st in chunk]

    def check_winning(self, skus):
        return []          # nobody is "already gone"

    def _send(self, *a, **k):
        self.sends.append((a, k))
        raise AssertionError("no DELETE may be sent in this scenario")


class FakeQueueTab:
    id = 7

    def __init__(self):
        self.appended = []
        self.batches = []
        self.row_deletes = []
        self.spreadsheet = self

    def batch_update(self, data, **kw):
        if isinstance(data, dict):           # spreadsheet.batch_update: row removals
            self.row_deletes.append(data["requests"])
        else:
            self.batches.append(list(data))

    def append_rows(self, rows, **kw):
        self.appended.extend(rows)

    def update(self, *a, **k):
        raise AssertionError("no queue cell may be updated in this scenario")


class FakeNotify:
    def __init__(self):
        self.sent = []

    def send_alert_email(self, subject, body, routine=False):
        self.sent.append((subject, routine))


@pytest.fixture
def harness(monkeypatch):
    class H:
        pass
    h = H()
    h.onbuy, h.tab, h.notify = FakeOnBuy(), FakeQueueTab(), FakeNotify()
    monkeypatch.setitem(sys.modules, "notify", h.notify)
    monkeypatch.setattr(dr.supabase_db, "mark_listing_inactive", lambda skus: True)

    def arm(created_n, on_sheet, queue=None):
        created = [{"sku": f"SKU{i:04d}", "price": 10.0, "active": True} for i in range(created_n)]
        sheet = {created[i]["sku"] for i in range(on_sheet)}
        monkeypatch.setattr(dr.supabase_db, "fetch_created_rows", lambda: created)
        monkeypatch.setattr(dr, "_product_tab_skus", lambda book: (sheet, {dr._zeroless(s) for s in sheet}))
        monkeypatch.setattr(dr, "_queue", lambda book: (h.tab, dict(queue or {})))
    h.arm = arm
    return h


def test_incident_replay_empty_sheet_read_changes_nothing(harness):
    harness.arm(created_n=1000, on_sheet=0)          # the wrong-tab read: nothing found on the sheet
    dr.run(object(), harness.onbuy)
    assert harness.onbuy.updates == []               # no stock zeroed
    assert harness.tab.appended == []                # nothing queued
    assert harness.onbuy.sends == []                 # nothing deleted
    assert harness.notify.sent == [("Delist reconciler refused to act", False)]   # loud, never routine


def test_due_deletions_are_held_while_the_read_looks_broken(harness):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime(dr.TS)
    queue = {f"SKU{i:04d}": {"row": i + 2, "first": old, "zeroed": old, "deleted": "", "note": ""}
             for i in range(400)}                    # 400 queued entries, all past the grace window
    harness.arm(created_n=1000, on_sheet=0, queue=queue)
    dr.run(object(), harness.onbuy)
    assert harness.onbuy.sends == []                 # FakeOnBuy._send would raise if a DELETE went out
    assert [s for s, _r in harness.notify.sent] == ["Delist reconciler refused to act"]


def test_unreadable_product_tab_is_a_refusal_not_an_empty_sheet(harness, monkeypatch):
    harness.arm(created_n=1000, on_sheet=1000)

    def boom(book):
        raise RuntimeError("product tab 'OnBuy Categories' has no SKU column")
    monkeypatch.setattr(dr, "_product_tab_skus", boom)
    dr.run(object(), harness.onbuy)
    assert harness.onbuy.updates == [] and harness.tab.appended == []
    assert [s for s, _r in harness.notify.sent] == ["Delist reconciler refused to act"]


def test_normal_small_deletion_is_still_handled(harness):
    harness.arm(created_n=1000, on_sheet=990)        # ten rows really were deleted from the sheet
    dr.run(object(), harness.onbuy)
    assert len(harness.onbuy.updates) == 1
    assert len(harness.onbuy.updates[0]) == 10
    assert all(stock == 0 for _s, _p, stock in harness.onbuy.updates[0])    # stock zeroed
    assert len(harness.tab.appended) == 10                                  # queued for the grace window
    assert harness.notify.sent == [("Delist reconciler: sheet-deleted products taken off OnBuy", True)]  # routine


def test_a_sku_onbuy_already_reports_gone_is_remembered_and_not_asked_again(harness):
    asked = []

    def check(skus):
        asked.append(list(skus))
        return [{"sku": s, "error": "SKU not found"} for s in skus]
    harness.onbuy.check_winning = check
    harness.arm(created_n=1000, on_sheet=990)
    dr.run(object(), harness.onbuy)
    assert [r[4] for r in harness.tab.appended] == [dr.GONE_NOTE] * 10 and all(r[3] for r in harness.tab.appended)
    assert harness.onbuy.updates == [] and harness.onbuy.sends == []
    # the next run finds them on the queue tab and asks OnBuy nothing
    queue = {r[0]: {"row": i + 2, "first": r[1], "zeroed": "", "deleted": r[3], "note": r[4]} for i, r in enumerate(harness.tab.appended)}
    asked.clear()
    harness.arm(created_n=1000, on_sheet=990, queue=queue)
    dr.run(object(), harness.onbuy)
    assert asked == [] and harness.tab.row_deletes == []


def test_finished_rows_are_kept_a_month_and_removed_in_one_write(harness):
    ago = lambda d: (datetime.now(timezone.utc) - timedelta(days=d)).strftime(dr.TS)
    queue = {f"SKU{990 + i:04d}": {"row": i + 2, "first": ago(d), "zeroed": "", "deleted": ago(d), "note": dr.GONE_NOTE}
             for i, d in enumerate([8, 29, 31, 45])}
    queue["SKU0001"] = {"row": 6, "first": ago(3), "zeroed": "", "deleted": ago(2), "note": ""}     # back on the sheet
    harness.arm(created_n=1000, on_sheet=990, queue=queue)
    dr.run(object(), harness.onbuy)
    assert len(harness.tab.row_deletes) == 1
    assert [q["deleteDimension"]["range"]["startIndex"] + 1 for q in harness.tab.row_deletes[0]] == [6, 5, 4]


def test_delete_notes_are_written_in_one_batch(harness):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime(dr.TS)
    queue = {f"SKU{i:04d}": {"row": i - 988, "first": old, "zeroed": old, "deleted": "", "note": ""} for i in range(990, 1000)}

    class Resp:
        def __init__(self, sku):
            self.sku = sku

        def json(self):
            return {"results": {self.sku: {"status": "ok"}}}
    harness.onbuy._send = lambda *a, **k: Resp(k["json"]["skus"][0])
    harness.arm(created_n=1000, on_sheet=990, queue=queue)
    dr.run(object(), harness.onbuy)
    assert len(harness.tab.batches) == 1 and len(harness.tab.batches[0]) == 10
    assert all(m["range"].startswith("D") for m in harness.tab.batches[0])


def test_what_onbuy_confirms_as_gone_is_remembered_even_when_the_run_refuses(harness):
    harness.onbuy.check_winning = lambda skus: [{"sku": s, "error": "SKU not found"} for s in skus if int(s[3:]) < 500]
    harness.arm(created_n=1000, on_sheet=0)          # 500 really gone, 500 look live: too many, refuse
    dr.run(object(), harness.onbuy)
    assert len(harness.tab.appended) == 500 and all(r[4] == dr.GONE_NOTE for r in harness.tab.appended)
    assert harness.onbuy.updates == [] and harness.onbuy.sends == []
    assert [s for s, _r in harness.notify.sent] == ["Delist reconciler refused to act"]
