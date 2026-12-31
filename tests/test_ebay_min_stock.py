"""EBAY_MIN_STOCK (user 2026-12-31): an eBay item with fewer left than this is held at stock 0, but it is not a dead row."""
import sys
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("gspread")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import generate_xml as gx  # noqa: E402
import purge_dead_rows as pd  # noqa: E402

URL = "https://www.ebay.co.uk/itm/123456789012"


class Answer:
    status_code, headers, text = 200, {}, ""

    def __init__(self, avail):
        self.avail = avail

    def json(self):
        return {"title": "Widget", "price": {"value": "10.00", "currency": "GBP"}, "description": "<p>Spec</p>", "condition": "New",
                "localizedAspects": [], "estimatedAvailabilities": [self.avail]}


@pytest.fixture
def look(monkeypatch):
    def go(avail, least="3", cap="2"):
        monkeypatch.setenv("EBAY_MIN_STOCK", least)
        monkeypatch.setenv("LISTING_STOCK_CAP", cap)
        monkeypatch.setattr(gx.requests, "get", lambda *a, **k: Answer(dict({"estimatedAvailabilityStatus": "IN_STOCK"}, **avail)))
        ok, data = gx.get_ebay_data(URL, "t")
        return ok, data["stock"], data.get("low_stock")
    return go


@pytest.mark.parametrize("left,stock,low", [(1, 0, 1), (2, 0, 2), (3, 2, 0), (50, 2, 0)])
def test_two_or_fewer_left_is_out_of_stock(look, left, stock, low):
    assert look({"estimatedAvailableQuantity": left}) == (True, stock, low)


def test_off_without_the_setting(look):
    assert look({"estimatedAvailableQuantity": 1}, least="") == (True, 1, 0)
    assert look({"estimatedAvailableQuantity": 2}, least="0") == (True, 2, 0)


def test_more_than_ten_and_unknown_numbers_are_never_held(look):
    assert look({"availabilityThresholdType": "MORE_THAN", "estimatedAvailabilityThreshold": 10}) == (True, 2, 0)
    assert look({}) == (True, 2, 0)


def test_really_sold_out_stays_sold_out(look):
    assert look({"estimatedAvailabilityStatus": "OUT_OF_STOCK"})[:2] == (False, 0)


def row(flag):
    return {"stock": 0, "checked": "2026-12-31 10:00:00", "url": URL, "sync": "Synced", "brand": "Acme", "flag": flag}


def test_the_clean_up_leaves_a_held_row_alone_and_still_takes_a_sold_out_one():
    assert pd.classify(row(f"{gx.LOW_STOCK_NOTE}: 2 left"), date(2026, 12, 31)) is None
    assert pd.classify(row(""), date(2026, 12, 31)) == "oos"
    assert not any(m in "skipped: only 2 left on ebay - listed by itself when more arrive" for m in getattr(pd, "DEAD_MARKERS", ()))


def test_the_syncs_hand_the_setting_over():
    for f in ("run.yml", "run_amazon.yml"):
        assert "EBAY_MIN_STOCK: ${{ vars.EBAY_MIN_STOCK }}" in (ROOT / ".github" / "workflows" / f).read_text(encoding="utf-8")
