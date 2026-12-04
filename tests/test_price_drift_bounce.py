"""The bounce handler (2026-12-04, two wrong orders in one night): runtime
discovery of corrupted platform SKUs, and what happens to a listing whose
by-SKU writes OnBuy refuses while it stays sellable."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import audit_price_drift as audit


# ------------------------------------------------------------ discovery

def test_discovery_pairs_leading_zero_and_spaced_twins():
    wire = audit.discover_aliases(["371763399077", "555 123", "777"],
                                  ["0371763399077", "555123", "777"])
    # 777 is live under its own string - nothing to discover for it
    assert wire == {"371763399077": "0371763399077", "555 123": "555123"}


def test_discovery_drops_ambiguous_pairs_entirely():
    # two sheet SKUs normalise alike: a write could hit the wrong listing, so neither is paired
    assert audit.discover_aliases(["0123", "123"], ["00123"]) == {}
    # two live twins for one sheet SKU: same refusal
    assert audit.discover_aliases(["123"], ["0123", "00123"]) == {}


def test_discovery_never_pairs_a_decorated_me_too_sku():
    # "-AMM" etc. are OTHER listings (me-too decorations), not corrupted twins
    assert audit.discover_aliases(["181284751939"], ["181284751939-AMM"]) == {}


# ------------------------------------------------------------ classification

def test_bounce_action_classes():
    assert audit.bounce_action((10.0, 0, "S", 2), None, False)[0] == "ignore"              # not live: harmless
    assert audit.bounce_action((10.0, 0, "S", 2), (10.0, 3, "t"), False)[0] == "delete"    # oversell risk
    assert audit.bounce_action((100.0, 5, "S", 2), (29.86, 4, "t"), False)[0] == "delete"  # sells at a loss
    assert audit.bounce_action((100.0, 5, "S", 2), (100.0, 4, "t"), True)[0] == "delete"   # wrong-content held
    assert audit.bounce_action((100.0, 5, "S", 2), (100.0, 9, "t"), False)[0] == "report"  # stock drift only
    assert audit.bounce_action((100.0, 5, "S", 2), (29.86, 0, "t"), False)[0] == "report"  # cheap but stock 0: cannot sell


# ------------------------------------------------------------ handle_bounces

class FakeOnBuy:
    site_id = 2000

    def __init__(self, refuse=()):
        self.deleted = []
        self.refuse = set(refuse)

    def _send(self, method, url, *, what, **kwargs):
        assert method == "DELETE" and url.endswith("/listings/by-sku")
        sku = kwargs["json"]["skus"][0]
        if sku in self.refuse:
            return SimpleNamespace(status_code=400, text="SKU does not exist", headers={})
        self.deleted.append(sku)
        return SimpleNamespace(status_code=200, text='{"success":true}', headers={})


def _bounce(onbuy, failures, sheet, live_state, wire=None, held=frozenset(), protected=frozenset(), raw=None):
    audit.handle_bounces(onbuy, failures, sheet, live_state, raw or {}, wire or {}, set(held), set(protected))


def test_handler_deletes_the_dangerous_and_skips_the_rest(monkeypatch):
    onbuy = FakeOnBuy()
    failures = [("A", "SKU does not exist"),       # sheet 0, live sells -> delete
                ("B", "SKU does not exist"),       # underpriced, live via discovered wire -> delete "0B"
                ("C", "price below minimum"),      # not the bounce class -> untouched
                ("D", "SKU does not exist")]       # not live anywhere -> ignore
    sheet = {"A": (10.0, 0, "S", 2), "B": (50.0, 5, "S", 3), "C": (5.0, 1, "S", 4), "D": (9.0, 2, "S", 5)}
    live_state = {"A": (10.0, 3, "t"), "B": (20.0, 2, "t"), "C": (5.0, 1, "t")}
    _bounce(onbuy, failures, sheet, live_state, wire={"B": "0B"})
    assert onbuy.deleted == ["A", "0B"]


def test_handler_never_deletes_a_protected_sku(monkeypatch):
    onbuy = FakeOnBuy()
    _bounce(onbuy, [("A", "SKU does not exist")],
            {"A": (10.0, 0, "S", 2)}, {"A": (10.0, 3, "t")}, protected={"A"})
    assert onbuy.deleted == []


def test_handler_respects_the_per_run_delete_cap(monkeypatch):
    monkeypatch.setattr(audit, "BOUNCE_DELETE_MAX", 1)
    onbuy = FakeOnBuy()
    failures = [("A", "SKU does not exist"), ("B", "SKU does not exist")]
    sheet = {"A": (10.0, 0, "S", 2), "B": (10.0, 0, "S", 3)}
    live_state = {"A": (10.0, 3, "t"), "B": (10.0, 4, "t")}
    _bounce(onbuy, failures, sheet, live_state)
    assert onbuy.deleted == ["A"]


def test_handler_reports_the_undeletable_as_the_ticket_class(monkeypatch):
    onbuy = FakeOnBuy(refuse={"A"})
    _bounce(onbuy, [("A", "SKU does not exist")],
            {"A": (10.0, 0, "S", 2)}, {"A": (10.0, 3, "t")})
    assert onbuy.deleted == []          # refused both times, reported for the OnBuy ticket


def test_handler_held_listing_is_deleted_without_a_recreate(monkeypatch, caplog):
    import logging
    onbuy = FakeOnBuy()
    with caplog.at_level(logging.INFO):
        _bounce(onbuy, [("H", "SKU does not exist")],
                {"H": (29.86, 5, "eBay", 718)}, {"H": (29.86, 4, "t")}, held={"H"})
    assert onbuy.deleted == ["H"]
    assert "reset_deleted_rows" not in caplog.text      # a collision row must NOT recreate itself
