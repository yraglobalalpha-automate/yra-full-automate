"""AMAZON_OWN_OFFER_ONLY (2026-10-24): a product Amazon itself no longer sells must read as out of stock even when Keepa lists a
third-party offer (Arden 0000049897678-Messam took three orders that way). Off, the old rule stands."""
import keepa_client as kc


def product(amazon=-1, new=-1, avail=-1, **stats):
    current = [-1] * 20
    current[kc.IDX_AMAZON], current[kc.IDX_NEW] = amazon, new
    return {"productType": 0, "availabilityAmazon": avail, "stats": dict(current=current, **stats)}


def test_third_party_only_product_is_out_of_stock_under_the_own_offer_rule():
    p = product(new=3299, avail=-1)
    assert kc.choose_offer(p, use_buybox=False, own_only=False)[3] == "new"                     # the old rule: a source
    price, seller, availability, reason = kc.choose_offer(p, use_buybox=False, own_only=True)
    assert price == -1 and seller == "" and reason == "third-party-only"
    assert availability == "Third-party sellers only (no Amazon offer)"


def test_amazons_own_offer_still_counts_and_a_dead_product_stays_dead():
    p = product(amazon=4599, new=3299, avail=0)
    assert kc.choose_offer(p, use_buybox=False, own_only=True)[:2] == (4599, "Amazon")
    nothing = product()
    assert kc.choose_offer(nothing, use_buybox=False, own_only=True)[3] == "unavailable"
    assert kc.choose_offer(nothing, use_buybox=False, own_only=True)[2] == "No Amazon offer"


def test_buy_box_counts_only_when_amazon_holds_it():
    stats = dict(buyBoxPrice=3999, buyBoxIsShippable=True, buyBoxIsAmazon=False, buyBoxAvailabilityMessage="IN_STOCK")
    third = product(new=3999, avail=-1, **stats)
    assert kc.choose_offer(third, use_buybox=True, own_only=False)[3] == "buybox"
    assert kc.choose_offer(third, use_buybox=True, own_only=True)[3] == "third-party-only"
    stats["buyBoxIsAmazon"] = True
    own = product(new=3999, avail=-1, **stats)
    assert kc.choose_offer(own, use_buybox=True, own_only=True)[:2] == (3999, "Amazon")


def test_the_env_switch_is_off_unless_set():
    assert kc.OWN_OFFER_ONLY is False
    p = product(new=3299, avail=-1)
    assert kc.choose_offer(p, use_buybox=False)[3] == "new"


def test_page_temp_oos_without_a_buyable_buy_box_is_out_of_stock(monkeypatch):
    """2026-12-09 (user: "I just want the temporarily out of stock ones to be out of stock immediately"):
    Buy Box detail in hand + no buyable Buy Box = the page shows "Temporarily out of stock" -> held at 0,
    even when Keepa still lists a third-party "lowest New" offer. AMAZON_PAGE_OOS_HOLD=0 restores the old rule."""
    p = product(new=3299, avail=-1, buyBoxPrice=-1)
    price, seller, availability, reason = kc.choose_offer(p, use_buybox=True, own_only=False)
    assert price == -1 and reason == "no-buybox"
    assert "temporarily out of stock" in availability.lower()
    monkeypatch.setattr(kc, "PAGE_OOS_HOLD", False)
    assert kc.choose_offer(p, use_buybox=True, own_only=False)[3] == "new"


def test_a_buy_box_product_fetched_by_the_pass_is_read_with_the_detail():
    stats = dict(buyBoxPrice=2900, buyBoxIsShippable=True, buyBoxIsAmazon=False, buyBoxAvailabilityMessage="IN_STOCK")
    p = product(new=3299, avail=-1, **stats)
    p["_bb_pass"] = True
    assert kc.choose_offer(p)[3] == "buybox"


def test_buybox_pass_flags_only_third_party_sourced_products(monkeypatch):
    client = kc.KeepaClient("k", use_buybox=False)
    third = product(new=3299, avail=-1)
    own = product(amazon=4599, new=3299, avail=0)
    seen = {}

    def fake(self, chunk, buybox):
        seen["chunk"], seen["buybox"] = list(chunk), buybox
        return {a: dict(third) for a in chunk}

    monkeypatch.setattr(kc.KeepaClient, "_fetch_chunk", fake)
    found = client.buybox_pass({"B0THIRD0001": third, "B0AMAZON001": own})
    assert list(found) == ["B0THIRD0001"] and seen["buybox"] is True
    assert found["B0THIRD0001"]["_bb_pass"] is True
    # a client that already asks for the Buy Box needs no second pass
    assert kc.KeepaClient("k", use_buybox=True).buybox_pass({"B0THIRD0001": third}) == {}

def test_low_page_stock_is_out_of_stock_when_the_minimum_is_set(monkeypatch):
    """2026-12-10 (user: "Apply minimum stock limit 5 on GTV Amazon, else out of stock if less than
    that"): a Buy Box with fewer units left than AMAZON_MIN_STOCK reads as out of stock; a page with
    an unknown quantity, or at least the minimum, is untouched."""
    monkeypatch.setattr(kc, "MIN_STOCK", 5)
    stats = dict(buyBoxPrice=3999, buyBoxIsShippable=True, buyBoxIsAmazon=False,
                 buyBoxAvailabilityMessage="IN_STOCK", stockBuyBox=2)
    price, seller, availability, reason = kc.choose_offer(product(new=3999, avail=-1, **stats), use_buybox=True)
    assert price == -1 and seller == "" and reason == "low-stock"
    assert "Only 2 left" in availability and "minimum of 5" in availability
    stats["stockBuyBox"] = 5
    assert kc.choose_offer(product(new=3999, avail=-1, **stats), use_buybox=True)[3] == "buybox"
    del stats["stockBuyBox"]
    assert kc.choose_offer(product(new=3999, avail=-1, **stats), use_buybox=True)[3] == "buybox"


def test_low_page_stock_holds_amazons_own_offer_only_when_amazon_holds_the_box(monkeypatch):
    monkeypatch.setattr(kc, "MIN_STOCK", 5)
    own = product(amazon=4599, avail=0, buyBoxIsAmazon=True, stockBuyBox=1)
    assert kc.choose_offer(own, use_buybox=False)[3] == "low-stock"
    someone_elses_box = product(amazon=4599, avail=0, buyBoxIsAmazon=False, stockBuyBox=1)
    assert kc.choose_offer(someone_elses_box, use_buybox=False)[3] == "amazon"


def test_the_minimum_stock_switch_is_off_unless_set():
    assert kc.MIN_STOCK == 0
    stats = dict(buyBoxPrice=3999, buyBoxIsShippable=True, buyBoxIsAmazon=False,
                 buyBoxAvailabilityMessage="IN_STOCK", stockBuyBox=1)
    assert kc.choose_offer(product(new=3999, avail=-1, **stats), use_buybox=True)[3] == "buybox"


# --- known quantity rides the availability text (2026-12-14 risk tiering) ---

def test_amazon_own_known_qty_in_text():
    p = product(amazon=599, avail=0, buyBoxIsAmazon=True, stockBuyBox=12)
    price, seller, availability, reason = kc.choose_offer(p, use_buybox=False, own_only=False)
    assert reason == "amazon" and availability == "In stock (Amazon, 12 left)"


def test_amazon_own_unknown_qty_keeps_plain_text():
    p = product(amazon=599, avail=0, buyBoxIsAmazon=True)
    assert kc.choose_offer(p, use_buybox=False, own_only=False)[2] == "In stock (Amazon)"


def test_buybox_known_qty_in_text():
    p = product(new=3999, avail=-1, buyBoxPrice=3999, buyBoxIsShippable=True,
                buyBoxIsAmazon=False, buyBoxAvailabilityMessage="IN_STOCK", stockBuyBox=9)
    price, seller, availability, reason = kc.choose_offer(p, use_buybox=True, own_only=False)
    assert reason == "buybox" and availability == "In stock (Buy Box, 9 left)"


def test_buybox_unknown_qty_keeps_plain_text():
    p = product(new=3999, avail=-1, buyBoxPrice=3999, buyBoxIsShippable=True,
                buyBoxIsAmazon=False, buyBoxAvailabilityMessage="IN_STOCK")
    assert kc.choose_offer(p, use_buybox=True, own_only=False)[2] == "In stock (Buy Box)"


# --- slow-delivery hold (2026-12-17, user: "hold products with delivery longer than 2-3 days") ---

def test_amazon_dispatch_delay_over_the_limit_holds(monkeypatch):
    monkeypatch.setattr(kc, "MAX_DELIVERY_DAYS", 3)
    p = product(amazon=599, avail=0)
    p["availabilityAmazonDelay"] = [96, 168]           # 4-7 days
    price, seller, availability, reason = kc.choose_offer(p, use_buybox=False, own_only=False)
    assert price == -1 and reason == "slow-delivery"
    assert "up to 7 days" in availability and "3-day limit" in availability


def test_delay_within_the_limit_and_no_delay_stay_live(monkeypatch):
    monkeypatch.setattr(kc, "MAX_DELIVERY_DAYS", 3)
    quick = product(amazon=599, avail=0)
    quick["availabilityAmazonDelay"] = [24, 72]        # 1-3 days
    assert kc.choose_offer(quick, use_buybox=False, own_only=False)[3] == "amazon"
    assert kc.choose_offer(product(amazon=599, avail=0), use_buybox=False, own_only=False)[3] == "amazon"


def test_the_delivery_switch_is_off_unless_set():
    assert kc.MAX_DELIVERY_DAYS == 0
    p = product(amazon=599, avail=0)
    p["availabilityAmazonDelay"] = [240, 480]          # 10-20 days, but the switch is off
    assert kc.choose_offer(p, use_buybox=False, own_only=False)[3] == "amazon"
