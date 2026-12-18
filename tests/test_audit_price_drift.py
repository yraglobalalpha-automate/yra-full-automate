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
