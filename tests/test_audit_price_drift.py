"""expected_stock: what the audit assumes the sync would push for a row -
the LISTING_STOCK_CAP clamp, then the PRICE_HOLD_MIN hold (2026-12-18)."""
import audit_price_drift as audit


def test_expected_stock_applies_the_cap_then_the_price_hold(monkeypatch):
    monkeypatch.setattr(audit, "STOCK_CAP", 2)
    monkeypatch.setattr(audit, "PRICE_HOLD_MIN", 200.0)
    assert audit.expected_stock(497.79, 2) == 0          # at/above the hold -> 0
    assert audit.expected_stock(200.0, 5) == 0           # boundary is inclusive
    assert audit.expected_stock(199.99, 5) == 2          # below the hold -> capped
    assert audit.expected_stock(19.99, 1) == 1           # under both -> untouched


def test_expected_stock_switches_off_cleanly(monkeypatch):
    monkeypatch.setattr(audit, "STOCK_CAP", 0)
    monkeypatch.setattr(audit, "PRICE_HOLD_MIN", 0.0)
    assert audit.expected_stock(497.79, 7) == 7


# --- Buy Box: only a price the engine really lowered is left alone (2026-12-29) ---
def _tab(*rows):
    return [["SKU", "Our Price", "Buy Box Price", "Winning", "Action", "New Price", "Floor", "Decided At"],
            ["run", "candidates 9", "", "", "", "", "", "LIVE"], *rows]


def test_only_repriced_rows_are_defended():
    rows = _tab(["1", "20.00", "19.00", "no", "REPRICE", "18.99", "15.00", "t"],
                ["2", "20.00", "21.00", "no", "CHEAPER-NOT-WINNING", "", "", "t"],
                ["3", "20.00", "19.00", "no", "NO-COST", "", "", "t"],
                ["4", "20.00", "9.00", "no", "HELD", "", "15.00", "t"],
                ["5", "10.00", "9.00", "no", "HELD-RESTORED", "22.00", "15.00", "t"],
                ["1,234", "20.00", "19.00", "no", "REPRICE", "1,018.99", "15.00", "t"])
    assert audit.defended_prices(rows) == {"1": 18.99, "1234": 1018.99}


def test_an_unknown_tab_defends_nothing():
    assert audit.defended_prices([]) == {}
    assert audit.defended_prices([["SKU"], ["run"], ["1"]]) == {}


def test_a_price_under_the_chosen_one_is_not_defended():
    assert audit.is_defended("1", 18.99, {"1": 18.99})
    assert audit.is_defended("1", 19.50, {"1": 18.99})
    assert not audit.is_defended("1", 17.00, {"1": 18.99})
    assert not audit.is_defended("2", 18.99, {"1": 18.99})
