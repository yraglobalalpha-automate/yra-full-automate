"""Amazon price, stock and content for the Amazon tab, through the Keepa API.

Amazon offers no supplier API (SP-API is bound to a seller account, the
Product Advertising API is affiliate-only and was retired in May 2026), so
the Amazon tab is fed by Keepa - a paid data service tracking amazon.co.uk.
One product request answers up to 100 ASINs for one token each with the
current Amazon price, the lowest third-party New price, Amazon's own
availability, barcodes, images, bullet points and the category tree, and
refreshes its copy first when it is older than about an hour. Every
response carries the token bucket (tokensLeft / refillIn / refillRate);
this client paces itself on that instead of failing on 429.
Docs: https://keepa.com/api-docs/product.html

get_amazon_data() returns the same (available, data) shape as
generate_xml.get_ebay_data() (see empty_ebay_response there) plus a few
Amazon-only keys, so the row loop downstream stays supplier-agnostic.
"""
import logging
import math
import os
import re
import time
from datetime import date, datetime, timezone

import requests

from retry_utils import PermanentError, TransientError, with_retry
from sanitize import sanitize_description, strip_emojis, validate_images

logger = logging.getLogger("onbuy_sync")

BASE_URL = "https://api.keepa.com"
DOMAIN_UK = 2                       # amazon.co.uk
KEEPA_EPOCH_OFFSET_MIN = 21564000   # Keepa time (minutes) -> Unix minutes
IMAGE_BASE = "https://m.media-amazon.com/images/I/"
BATCH = 100                         # ASINs per product request
DEFAULT_STOCK = int(os.getenv("AMAZON_DEFAULT_STOCK") or "5")
# +2 tokens per product: the Buy Box price including shipping and who holds
# it. Off by default - Amazon's own price plus the lowest New offer cover
# most rows for the base 1 token.
USE_BUYBOX = (os.getenv("KEEPA_BUYBOX") or "").strip().lower() in ("1", "yes", "true")
# 2026-10-24 (Arden 0000049897678-Messam: three orders for a product Amazon itself no longer sold - Keepa still listed a third-party
# "lowest New" offer and this module accepted it as a source). AMAZON_OWN_OFFER_ONLY=1: only Amazon's own in-stock offer counts
# (and, with KEEPA_BUYBOX, a Buy Box held by Amazon); a product left to third-party sellers reads as out of stock. Off = the old rule.
OWN_OFFER_ONLY = (os.getenv("AMAZON_OWN_OFFER_ONLY") or "").strip().lower() in ("1", "yes", "true")
# 2026-11-20 (user: "want the temp out of stock ones to be out of stock first on onbuy"). When Amazon's OWN offer is
# back-ordered (3) or dispatch-delayed (4) - the states the Temp Out of Stock column shows as YES - the row reads as
# out of stock on OnBuy even when third-party sellers or the Buy Box still offer it: the supplier we buy from cannot
# ship now, and overselling is the costlier mistake. AMAZON_TEMP_OOS_HOLD=0 restores the old rule (a third-party offer
# keeps the row live). A product with NO Amazon offer at all (-1) is untouched: third-party sourcing stays as it was.
TEMP_OOS_HOLD = (os.getenv("AMAZON_TEMP_OOS_HOLD") or "1").strip().lower() not in ("0", "no", "false", "off")
# 2026-12-09 (user: "I just want the temporarily out of stock ones to be out of stock immediately"). When the Buy Box
# detail is in hand and NO seller holds a buyable Buy Box - the state Amazon's page shows as "Temporarily out of stock" -
# the row reads as out of stock even when Keepa still lists a third-party "lowest New" offer: that offer is not what the
# page sells right now. Products that would be sourced from such an offer get the Buy Box detail through buybox_pass
# (+2 tokens each, capped by KEEPA_BUYBOX_PASS_MAX). AMAZON_PAGE_OOS_HOLD=0 restores the old rule.
PAGE_OOS_HOLD = (os.getenv("AMAZON_PAGE_OOS_HOLD") or "1").strip().lower() not in ("0", "no", "false", "off")
BUYBOX_PASS_MAX = int(os.getenv("KEEPA_BUYBOX_PASS_MAX") or "800")

# 2026-12-10 (user): "minimum stock limit 5" - a page selling its last units ("Only N left in stock",
# Keepa stats.stockBuyBox) can oversell a 5-stock OnBuy listing. With AMAZON_MIN_STOCK=N (0 = off) an
# Amazon- or Buy-Box-sourced row whose page quantity is known and under N reads as out of stock; the
# product fetch then carries Keepa's stock data (+1 token per product, probed 2026-12-10).
MIN_STOCK = int(os.getenv("AMAZON_MIN_STOCK") or "0")
# 2026-12-17 (user: "hold products with delivery longer than 2-3 days"): Amazon's own stated
# dispatch delay (availabilityAmazonDelay, [min,max] in HOURS) with a max over this many days
# reads as out of stock. 0 = off; a page with no delay data never holds.
MAX_DELIVERY_DAYS = int(os.getenv("AMAZON_MAX_DELIVERY_DAYS") or "0")
# 1800 (2026-12-10): the Buy Box detail tripled the token cost per product; a drained bucket needs
# ~16 min to cover one 100-product batch, and the old 600s cap made whole syncs fail on retries.
MAX_WAIT_FOR_TOKENS = int(os.getenv("KEEPA_MAX_WAIT_SECONDS") or "1800")
# Keepa's "update" parameter: refresh the product from Amazon if its copy is
# older than this many hours. The documented default (1) still handed the
# first probe a 22-hour-old product (2026-09-09), so the default here is 0 =
# always fetch live - which costs 1 extra token only when Keepa's copy is
# under an hour old, rare on a 2-hourly cadence. "off" leaves the parameter
# out (Keepa's own 1-hour rule); a blank repo variable means the default.
UPDATE_HOURS = (os.getenv("KEEPA_UPDATE_HOURS") or "0").strip().lower()
if UPDATE_HOURS in ("off", "none"):
    UPDATE_HOURS = ""

# stats.current / csv price-type indexes (Keepa "Price Type indexing")
IDX_AMAZON, IDX_NEW, IDX_COUNT_NEW, IDX_BUY_BOX_SHIPPING = 0, 1, 11, 18
IDX_NEW_FBM_SHIPPING, IDX_NEW_FBA = 7, 10      # the third-party price types: lowest New FBM offer INCLUDING shipping, lowest New FBA offer

# The USUAL price, not a discount (2026-10-10, user: "a voucher or sale discount at the sourcing must not apply on OnBuy - fetch the real
# sourcing price only"). stats.current is what the offer costs RIGHT NOW: a Lightning / Prime-Exclusive / Deal-of-the-Day price, a seller's
# sale, a short dip. Priced from that, an OnBuy listing falls with every deal (the Amazon tab re-derives its price on every visit) and shows
# as "on sale" next to the RRP it was created with - and the order arrives after the deal has ended. So the cost basis is the price the
# product NORMALLY sells at: never below the current price, and at least the LOWER of its 30- and 90-day averages (the lower one, so that a
# short price spike cannot inflate it), lifted by at most REGULAR_MAX_UPLIFT_PERCENT of the current price. Vouchers / coupons
# (product["coupon"]) are never part of Keepa's price arrays, so they cannot lower the price. KEEPA_REGULAR_PRICE=0 switches the rule off.
REGULAR_PRICE = (os.getenv("KEEPA_REGULAR_PRICE") or "1").strip().lower() not in ("0", "no", "false", "off")
try:
    REGULAR_MAX_UPLIFT_PERCENT = float(os.getenv("KEEPA_REGULAR_MAX_UPLIFT_PERCENT") or "35")
except ValueError:
    REGULAR_MAX_UPLIFT_PERCENT = 35.0
REGULAR_LIFTED = 0          # prices lifted from a discount to the usual level in this process (the sync prints it at the end)

# 2026-11-20 (user: Amazon runs Black Friday deals until 30 Nov; "make it pick the black friday sale price"): until
# KEEPA_DEAL_PRICE_UNTIL (a date YYYY-MM-DD, INCLUSIVE, UTC) the usual-price rule above is SUSPENDED and the cost
# basis is the offer's CURRENT price, deals included. After the date the rule is back by itself - no revert needed.
# Empty = off. The drop guard below stays on throughout, so an error price under DROP_HOLD_PERCENT % of the usual
# level is still refused (a Black Friday deal deeper than 60% off would be held too - raise the guard if one is).
_DEAL_PRICE_UNTIL = (os.getenv("KEEPA_DEAL_PRICE_UNTIL") or "").strip()


def _deal_window_open():
    if not _DEAL_PRICE_UNTIL:
        return False
    try:
        return datetime.now(timezone.utc).date() <= date.fromisoformat(_DEAL_PRICE_UNTIL)
    except ValueError:
        logger.warning("KEEPA_DEAL_PRICE_UNTIL %r is not a date (YYYY-MM-DD) - ignored", _DEAL_PRICE_UNTIL)
        return False


DEAL_WINDOW = _deal_window_open()
if DEAL_WINDOW:
    logger.info("DEAL WINDOW until %s: cost basis is the current (deal) price; the usual-price lift is suspended", _DEAL_PRICE_UNTIL)

# 2026-10-27 (Arden 0000069168437 -Messam, ASIN B0FB2L7CCX: an order at GBP 19.73 for a product that normally sells at about GBP 40). Keepa showed
# Amazon's OWN offer at about a third of the usual price with availabilityAmazon 4 ("Delayed"): not buyable, so the Amazon branch of choose_offer
# skipped it - but Keepa's "lowest New" INCLUDES Amazon's own offer, so the very same price came back as "3rd party (lowest New)", and the usual-price
# rule above could lift it by 35% only. Two guards on the data already fetched (no extra tokens):
#  1. choose_offer: a lowest New that is not above Amazon's own unbuyable offer IS that offer, not a third-party seller;
#  2. drop_held: a price below DROP_HOLD_PERCENT % of the product's usual level (the lower of its 30- and 90-day averages) is an error price or a glitch,
#     never a source - the row reads as unavailable (stock 0) until the price is back. KEEPA_DROP_HOLD_PERCENT=0 switches guard 2 off.
try:
    DROP_HOLD_PERCENT = float(os.getenv("KEEPA_DROP_HOLD_PERCENT") or "40")
except ValueError:
    DROP_HOLD_PERCENT = 40.0
DROP_HELD = 0               # offers held by guard 2 in this process (the sync prints it at the end)

# 2026-10-27 (follow-up, user: "build the real price lookup"). Guards 1 and 2 refuse a product's cheapest-offer price - and in the request the sync makes (stats only) Keepa shows no third-party
# price type and no Buy Box, so such a row would simply go out of stock although the product IS on sale at its usual price (B0FB2L7CCX: one Prime FBA seller at about GBP 40 held the Buy Box).
# For the few flagged products only, real_price_pass makes a second request WITH the Buy Box detail (+2 tokens each): the offer a customer really buys, its price including shipping, who holds
# it. KEEPA_REAL_PRICE_LOOKUP=0 switches the second look off; KEEPA_REAL_PRICE_MAX (default 100) caps the products looked up per run, the rest stay held.
LOOKUP_REAL_PRICE = (os.getenv("KEEPA_REAL_PRICE_LOOKUP") or "1").strip().lower() not in ("0", "no", "false", "off")
try:
    LOOKUP_MAX = int(os.getenv("KEEPA_REAL_PRICE_MAX") or "100")
except ValueError:
    LOOKUP_MAX = 100
REAL_PRICE_FLAGGED = 0      # products the guards flagged for a second look in this process
REAL_PRICE_LOOKED_UP = 0    # ... of which a Buy Box request answered
REAL_PRICE_USED = 0         # rows priced from that Buy Box (the sync prints it at the end)

# availabilityAmazon codes (the "sold by Amazon" offer only)
AVAILABILITY_TEXT = {
    -1: "No Amazon offer",
    0: "In stock (Amazon)",
    1: "Pre-order",
    2: "Unknown",
    3: "Back-order",
    4: "Delayed",
}

# 2026-11-20 (user: "the temporary out of stock and delivery time in a separate column"). Two informational sheet columns,
# written on every visit, no pricing/stock behaviour change. Keepa reports availability for Amazon's OWN offer only:
# "Temp Out of Stock" = YES when that offer is orderable but not shippable now (3 back-order, 4 dispatch delayed - Amazon's
# "temporarily out of stock" page), NO when in stock, Pre-order/Unknown as such, blank when Amazon has no offer.
# "Delivery Time" = availabilityAmazonDelay's [min, max] dispatch delay, documented in HOURS, shown in days.
def availability_extras(product):
    """(temp_oos, delivery) texts for the Amazon tab's extra columns."""
    avail = product.get("availabilityAmazon")
    avail = avail if isinstance(avail, int) else -1
    temp_oos = {0: "NO", 1: "Pre-order", 2: "Unknown", 3: "YES", 4: "YES"}.get(avail, "")
    delivery = ""
    delay = product.get("availabilityAmazonDelay")
    if isinstance(delay, (list, tuple)) and len(delay) == 2:
        try:
            lo, hi = int(delay[0]), int(delay[1])
        except (TypeError, ValueError):
            lo, hi = -1, -1
        if 0 <= lo <= hi and hi > 0:
            delivery = f"{lo // 24}-{math.ceil(hi / 24)} days"
    if not delivery:
        delivery = {0: "In stock", 1: "Pre-order", 3: "Back-order, no date", 4: "Delayed, no estimate"}.get(avail, "")
    return temp_oos, delivery


_ASIN_IN_URL_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d|product)/([A-Z0-9]{10})(?=[/?#]|$)", re.I)
_BARE_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$", re.I)


def parse_asin(url):
    """The ASIN in an amazon.* link (/dp/ASIN, /gp/product/ASIN) or a bare
    ASIN, upper-cased; "" when there is none."""
    s = str(url or "").strip()
    if _BARE_ASIN_RE.match(s):
        return s.upper()
    m = _ASIN_IN_URL_RE.search(s)
    return m.group(1).upper() if m else ""


def keepa_time_to_iso(minutes):
    """Keepa timestamps are minutes since an offset epoch."""
    try:
        seconds = (int(minutes) + KEEPA_EPOCH_OFFSET_MIN) * 60
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def empty_amazon_response(asin=""):
    """Same keys as generate_xml.empty_ebay_response(), plus the Amazon-only
    ones the tab's extra columns are written from."""
    return {
        "stock": 0,
        "price": 0,
        "description": "",
        "main_image": "",
        "additional_images": [],
        "title": "",
        "brand": "",
        "product_code": "",
        "condition": "New",
        "product_type": "",
        "asin": asin,
        "amazon_seller": "",
        "amazon_availability": "",
        "amazon_temp_oos": "",
        "amazon_delivery": "",
        "keepa_updated": "",
        "eans": [],
        "category_path": "",
        "amazon_type": "",
    }


def _price(current, idx):
    """A stats.current entry as a positive integer (pence), else -1."""
    try:
        value = int(current[idx])
    except (IndexError, TypeError, ValueError):
        return -1
    return value if value > 0 else -1


def _third_party_price(current):
    """The lowest third-party New price Keepa shows under a price type of its own (FBA; FBM including shipping), -1 when it shows none."""
    prices = [p for p in (_price(current, IDX_NEW_FBA), _price(current, IDX_NEW_FBM_SHIPPING)) if p > 0]
    return min(prices) if prices else -1


def _slow_delivery(product):
    """Held tuple when Amazon's stated dispatch delay exceeds MAX_DELIVERY_DAYS, else None."""
    if MAX_DELIVERY_DAYS <= 0:
        return None
    delay = product.get("availabilityAmazonDelay")
    if not (isinstance(delay, (list, tuple)) and len(delay) == 2):
        return None
    try:
        hi_days = math.ceil(int(delay[1]) / 24)
    except (TypeError, ValueError):
        return None
    if hi_days > MAX_DELIVERY_DAYS:
        return -1, "", f"Dispatch in up to {hi_days} days (over the {MAX_DELIVERY_DAYS}-day limit) - held at 0", "slow-delivery"
    return None


def _low_stock(stats, applies):
    """The held tuple when the Buy Box quantity is known and under AMAZON_MIN_STOCK, else None.
    An unknown or absent quantity never holds a row - only a page really showing "Only N left"."""
    if MIN_STOCK <= 0 or not applies:
        return None
    qty = stats.get("stockBuyBox")
    if isinstance(qty, int) and 0 < qty < MIN_STOCK:
        return -1, "", f"Only {qty} left on the page (under the minimum of {MIN_STOCK}) - held at 0", "low-stock"
    return None


def choose_offer(product, use_buybox=None, own_only=None):
    """(price_pence, seller, availability_text, reason) for the offer we would
    actually buy from; price -1 when nothing is buyable right now.

    Preference: Amazon's own offer when it is in stock; then, with
    KEEPA_BUYBOX, a shippable IN_STOCK Buy Box (price including shipping);
    then the lowest third-party New offer. Pre-order, back-order, delayed
    and "unknown" Amazon offers do not count as in stock - overselling is
    the costlier mistake, the same rule the eBay fetch applies.
    """
    if use_buybox is None:
        use_buybox = USE_BUYBOX or bool(product.get("_real_price")) or bool(product.get("_bb_pass"))       # a product fetched with the Buy Box detail is read with it
    own_only = OWN_OFFER_ONLY if own_only is None else own_only
    ptype = product.get("productType")
    if ptype == 4:
        return -1, "", "Invalid or removed ASIN", "dead"
    if ptype in (1, 2, 3):
        return -1, "", "No price data for this product type", "no-price-data"
    stats = product.get("stats") or {}
    current = stats.get("current") or []
    avail = product.get("availabilityAmazon")
    avail = avail if isinstance(avail, int) else -1
    if TEMP_OOS_HOLD and avail in (3, 4):
        return -1, "", f"{AVAILABILITY_TEXT[avail]} (Amazon temp out of stock - held at 0)", "amazon-temp-oos"

    amazon_price = _price(current, IDX_AMAZON)
    if avail == 0 and amazon_price > 0:
        slow = _slow_delivery(product)
        if slow:
            return slow
        # stockBuyBox is the Buy Box offer's quantity, so it speaks for Amazon's offer only when Amazon holds the box.
        held = _low_stock(stats, stats.get("buyBoxIsAmazon"))
        if held:
            return held
        qty = stats.get("stockBuyBox") if stats.get("buyBoxIsAmazon") else None
        if isinstance(qty, int) and qty > 0:
            # The page's known quantity rides the sheet so the rotation can re-check
            # a running-low source sooner (risk tiering, 2026-12-14).
            return amazon_price, "Amazon", f"In stock (Amazon, {qty} left)", "amazon"
        return amazon_price, "Amazon", AVAILABILITY_TEXT[0], "amazon"

    if use_buybox:
        bb_price = stats.get("buyBoxPrice")
        bb_ok = (isinstance(bb_price, int) and bb_price > 0
                 and stats.get("buyBoxIsShippable") is not False
                 and not stats.get("buyBoxIsPreorder")
                 and not stats.get("buyBoxIsBackorder")
                 and not stats.get("buyBoxIsUnqualified")
                 and not stats.get("buyBoxIsUsed")
                 and not stats.get("buyBoxIsWarehouseDeal")
                 and stats.get("buyBoxAvailabilityMessage") in (None, "IN_STOCK"))
        if bb_ok and (not own_only or stats.get("buyBoxIsAmazon")):
            ship = stats.get("buyBoxShipping")
            price = bb_price + (ship if isinstance(ship, int) and ship > 0 else 0)
            seller = "Amazon" if stats.get("buyBoxIsAmazon") else "3rd party (Buy Box)"
            held = _low_stock(stats, True)
            if held:
                return held
            qty = stats.get("stockBuyBox")
            if isinstance(qty, int) and qty > 0:
                return price, seller, f"In stock (Buy Box, {qty} left)", "buybox"
            return price, seller, "In stock (Buy Box)", "buybox"
        if PAGE_OOS_HOLD and not bb_ok:
            # No one holds a buyable Buy Box: Amazon's page shows "Temporarily out of stock". A third-party
            # "lowest New" offer in the stats is not what the page sells - held at 0 (2026-12-09).
            return -1, "", "No buyable Buy Box (page temporarily out of stock - held at 0)", "no-buybox"
    else:
        bb_ok = False

    new_price = _price(current, IDX_NEW)
    if amazon_price > 0 and avail != 0 and new_price >= amazon_price:
        # Keepa's "lowest New" includes Amazon's own offer: when that is the lowest, it is Amazon's unbuyable offer (delayed, back-order, pre-order,
        # unknown) and not a seller. Only the third-party price types can still be a source.
        new_price = _third_party_price(current)
        if new_price <= 0:
            return -1, "", f"{AVAILABILITY_TEXT.get(avail, 'Unknown')} (Amazon's own offer only)", "amazon-unbuyable"
    if own_only:
        if new_price > 0 or bb_ok:
            return -1, "", "Third-party sellers only (no Amazon offer)", "third-party-only"
        return -1, "", AVAILABILITY_TEXT.get(avail, "Unknown"), "unavailable"
    if new_price > 0:
        return new_price, "3rd party (lowest New)", "In stock (3rd party)", "new"
    return -1, "", AVAILABILITY_TEXT.get(avail, "Unknown"), "unavailable"


def _image_urls(product):
    urls = []
    for img in product.get("images") or []:
        if isinstance(img, dict):
            name = img.get("l") or img.get("m")
        else:
            name = img
        if name:
            urls.append(IMAGE_BASE + str(name).strip())
    if not urls and product.get("imagesCSV"):
        urls = [IMAGE_BASE + n.strip() for n in str(product["imagesCSV"]).split(",") if n.strip()]
    return urls


def _description_html(product):
    """Bullet points first (the spec-like "About this item" list), then the
    description; both through the same sanitizer as eBay text."""
    parts = []
    features = [str(f).strip() for f in (product.get("features") or []) if str(f or "").strip()]
    if features:
        parts.append("<ul>" + "".join(f"<li>{f}</li>" for f in features) + "</ul>")
    description = str(product.get("description") or "").strip()
    if description:
        parts.append("<p>" + description.replace("\n", "<br>") + "</p>")
    return sanitize_description("".join(parts))


def barcodes(product):
    """Every EAN/UPC/GTIN Keepa lists for the product, digits only, in order."""
    codes = []
    for key in ("eanList", "upcList", "gtinList"):
        for code in product.get(key) or []:
            digits = re.sub(r"\D", "", str(code))
            if digits and digits not in codes:
                codes.append(digits)
    return codes


def _category_names(product):
    names = [str((c or {}).get("name") or "").strip() for c in (product.get("categoryTree") or [])]
    return [n for n in names if n]


def regular_price(product, price, reason):
    """The price (pence) the chosen offer NORMALLY sells at: max(current, min(30-day average, 90-day average)) of the same price type,
    capped at +REGULAR_MAX_UPLIFT_PERCENT of the current price. `price` unchanged when the rule is off, the offer is not Amazon's own
    or the lowest New one (a Buy Box price is left alone), or Keepa has no average for it."""
    global REGULAR_LIFTED
    if not REGULAR_PRICE or DEAL_WINDOW or price <= 0 or reason not in ("amazon", "new"):
        return price
    stats = product.get("stats") or {}
    idx = IDX_AMAZON if reason == "amazon" else IDX_NEW
    averages = [v for v in (_price(stats.get("avg30") or [], idx), _price(stats.get("avg90") or [], idx)) if v > 0]
    if not averages:
        return price
    usual = max(price, min(averages))
    usual = min(usual, int(price * (1.0 + REGULAR_MAX_UPLIFT_PERCENT / 100.0)))
    if usual > price:
        REGULAR_LIFTED += 1
    return usual


def _drop_percent(product, price, reason):
    """The percentage of the product's usual level (the lower of the 30- and 90-day averages of the same price type; a Buy Box price is judged against the New averages) the offer is at
    when that is below DROP_HOLD_PERCENT, else None: no history, the guard off or an ordinary price."""
    if DROP_HOLD_PERCENT <= 0 or price <= 0 or reason not in ("amazon", "new", "buybox"):
        return None
    stats = product.get("stats") or {}
    idx = IDX_AMAZON if reason == "amazon" else IDX_NEW
    averages = [v for v in (_price(stats.get("avg30") or [], idx), _price(stats.get("avg90") or [], idx)) if v > 0]
    if not averages:
        return None
    usual = min(averages)
    if price * 100.0 >= usual * DROP_HOLD_PERCENT:
        return None
    return int(round(100.0 * price / usual))


def drop_held(product, price, reason):
    """'' normally; else the text for the sheet when the chosen offer's price is below DROP_HOLD_PERCENT % of the product's usual level: an error price or a glitch, not a source."""
    global DROP_HELD
    pct = _drop_percent(product, price, reason)
    if pct is None:
        return ""
    DROP_HELD += 1
    logger.info("PRICE DROP HELD: %s is at %d%% of its usual level - treated as unavailable until it recovers", str(product.get("asin") or "?"), pct)
    return f"Price held: now {pct}% of its usual level"


def needs_real_price(product):
    """True when guard 1 or guard 2 refuses the cheapest-offer price of this product and the real-price lookup has not looked at it yet."""
    if product.get("_real_price"):
        return False
    price, _seller, _availability, reason = choose_offer(product, use_buybox=False)
    return reason == "amazon-unbuyable" or _drop_percent(product, price, reason) is not None


def normalize_product(product, asin="", use_buybox=None):
    """(available, data) in get_ebay_data()'s shape for one Keepa product."""
    global REAL_PRICE_USED
    asin = asin or str(product.get("asin") or "").upper()
    price, seller, availability, _reason = choose_offer(product, use_buybox)
    held = drop_held(product, price, _reason)
    if held:
        price, availability = -1, held
    price = regular_price(product, price, _reason)
    if price > 0 and _reason == "buybox" and product.get("_real_price"):
        REAL_PRICE_USED += 1
    data = empty_amazon_response(asin)
    names = _category_names(product)
    temp_oos, delivery = availability_extras(product)
    data.update({
        "amazon_seller": seller,
        "amazon_availability": availability,
        "amazon_temp_oos": temp_oos,
        "amazon_delivery": delivery,
        "keepa_updated": keepa_time_to_iso(product.get("lastUpdate")),
        "eans": barcodes(product),
        "category_path": " > ".join(names),
        "product_type": names[-1] if names else str(product.get("type") or "").strip(),
        # Amazon's own product-type code ("MONITOR", "TELEVISION"): the key
        # of amazon_type_categories.csv, which decides the OnBuy category
        # before any word matching runs.
        "amazon_type": str(product.get("type") or "").strip().upper(),
    })
    if price <= 0:
        return False, data
    images = validate_images(_image_urls(product), max_images=11)
    data.update({
        "stock": DEFAULT_STOCK,
        "price": round(price / 100.0, 2),
        "description": _description_html(product),
        "main_image": images[0] if images else "",
        "additional_images": images[1:11],
        "title": strip_emojis(product.get("title") or ""),
        "brand": str(product.get("brand") or product.get("manufacturer") or "").strip(),
        "product_code": data["eans"][0] if data["eans"] else "",
    })
    return True, data


def get_amazon_data(asin, products):
    """Like get_ebay_data(): (available, data). An ASIN Keepa does not know
    is a definitive "not available" (nothing to build a listing from), the
    same signal as an eBay 404 - not a fetch failure."""
    product = products.get(asin) if asin else None
    if not product:
        logger.info("NOT IN KEEPA: %s", asin or "(no ASIN in the link)")
        data = empty_amazon_response(asin)
        data["amazon_availability"] = "Not found on Amazon/Keepa"
        return False, data
    available, data = normalize_product(product, asin)
    if not available:
        logger.info("UNAVAILABLE: %s (%s)", asin, data["amazon_availability"])
    return available, data


class KeepaClient:
    def __init__(self, api_key, domain=DOMAIN_UK, use_buybox=None, stats_days=90):
        if not api_key:
            raise PermanentError("KEEPA_API_KEY is not set")
        self.api_key = api_key
        self.domain = domain
        self.use_buybox = USE_BUYBOX if use_buybox is None else use_buybox
        self.stats_days = stats_days
        self.tokens_left = None
        self.refill_rate = None
        self.refill_in_ms = None
        self.tokens_consumed = 0

    @classmethod
    def from_env(cls):
        return cls(os.getenv("KEEPA_API_KEY") or "")

    def fetch_products(self, asins):
        """ASIN -> Keepa product object for every ASIN Keepa knows, fetched
        100 per call. Unknown ASINs are simply absent from the result."""
        wanted = list(dict.fromkeys(str(a).strip().upper() for a in asins if str(a or "").strip()))
        out = {}
        for start in range(0, len(wanted), BATCH):
            out.update(self._fetch_chunk(wanted[start:start + BATCH], self.use_buybox))
        return out

    def _fetch_chunk(self, chunk, buybox):
        """One product request for up to BATCH ASINs, with the Buy Box detail when `buybox` -> {ASIN: product}."""
        # Worst case per product: 1, +2 with Buy Box detail, +1 when a live
        # refresh is forced on a copy under an hour old.
        self._wait_for_tokens(len(chunk) * ((3 if buybox else 1) + (1 if UPDATE_HOURS == "0" else 0)))
        params = {
            "key": self.api_key,
            "domain": self.domain,
            "asin": ",".join(chunk),
            "stats": self.stats_days,
            "history": 0,
        }
        if buybox:
            params["buybox"] = 1
        if MIN_STOCK > 0:
            params["stock"] = 1
        if UPDATE_HOURS:
            params["update"] = int(UPDATE_HOURS)
        body = self._request("product", params)
        out = {}
        for product in body.get("products") or []:
            if isinstance(product, dict) and product.get("asin"):
                out[str(product["asin"]).upper()] = product
        return out

    def real_price_pass(self, products):
        """The real-price lookup: the few products whose cheapest-offer price guards 1 and 2 refuse get a second request WITH the Buy Box detail (+2 tokens each), so the offer a customer
        really buys - its price including shipping - can replace the phantom or error price -> {ASIN: product} to merge over `products`. Never raises: any trouble keeps the first answers
        and the guards then hold those rows (fail closed)."""
        global REAL_PRICE_FLAGGED, REAL_PRICE_LOOKED_UP
        if not LOOKUP_REAL_PRICE or self.use_buybox:
            return {}
        flagged = [asin for asin, product in products.items() if needs_real_price(product)]
        if not flagged:
            return {}
        REAL_PRICE_FLAGGED += len(flagged)
        total = len(flagged)
        if total > LOOKUP_MAX:
            logger.warning("Keepa real-price lookup: %d product(s) flagged, only the first %d are looked up this run (KEEPA_REAL_PRICE_MAX) - the others stay held", total, LOOKUP_MAX)
            flagged = flagged[:LOOKUP_MAX]
        found = {}
        try:
            for start in range(0, len(flagged), BATCH):
                for asin, product in self._fetch_chunk(flagged[start:start + BATCH], True).items():
                    product["_real_price"] = True
                    found[asin] = product
        except (TransientError, PermanentError) as exc:
            logger.warning("Keepa real-price lookup stopped (%s) - the products not looked up stay held", exc)
        REAL_PRICE_LOOKED_UP += len(found)
        logger.info("Keepa real-price lookup: %d product(s) flagged, %d looked up with the Buy Box detail", total, len(found))
        return found

    def buybox_pass(self, products):
        """The page-OOS lookup (2026-12-09): products that would be sourced from a third-party "lowest New" offer get a
        second request WITH the Buy Box detail (+2 tokens each, capped), so a page that really shows "Temporarily out
        of stock" (no buyable Buy Box) reads as out of stock instead of riding an offer the page does not sell.
        Never raises: any trouble keeps the first answers (those rows then keep the old third-party rule)."""
        if not PAGE_OOS_HOLD or self.use_buybox:
            return {}
        flagged = [asin for asin, product in products.items()
                   if not product.get("_real_price") and not product.get("_bb_pass")
                   and choose_offer(product, use_buybox=False)[3] == "new"]
        if not flagged:
            return {}
        if len(flagged) > BUYBOX_PASS_MAX:
            # Shuffle before cutting: a fixed head would get checked every run and the tail never (seen 12-10).
            random.shuffle(flagged)
            logger.warning("Keepa Buy Box pass: %d product(s) flagged, a random %d are looked up this run (KEEPA_BUYBOX_PASS_MAX) - the others keep the old rule", len(flagged), BUYBOX_PASS_MAX)
            flagged = flagged[:BUYBOX_PASS_MAX]
        found = {}
        try:
            for start in range(0, len(flagged), BATCH):
                for asin, product in self._fetch_chunk(flagged[start:start + BATCH], True).items():
                    product["_bb_pass"] = True
                    found[asin] = product
        except (TransientError, PermanentError) as exc:
            logger.warning("Keepa Buy Box pass stopped (%s) - the products not looked up keep the first answer", exc)
        logger.info("Keepa Buy Box pass: %d third-party-sourced product(s), %d looked up with the Buy Box detail", len(flagged), len(found))
        return found

    def _wait_for_tokens(self, needed):
        """The bucket refills every minute at refillRate; sleep out a
        shortfall rather than burn a 429 on it."""
        if self.tokens_left is None or self.tokens_left >= needed:
            return
        rate = self.refill_rate or 1
        shortfall = needed - self.tokens_left
        wait = min(MAX_WAIT_FOR_TOKENS, math.ceil(shortfall / rate) * 60 + 2)
        logger.info("Keepa: %s token(s) left, %d needed - waiting %ds for the refill (%s/min)",
                    self.tokens_left, needed, wait, rate)
        time.sleep(wait)

    def _note_tokens(self, body):
        if not isinstance(body, dict) or "tokensLeft" not in body:
            return
        self.tokens_left = body.get("tokensLeft")
        self.refill_rate = body.get("refillRate")
        self.refill_in_ms = body.get("refillIn")
        consumed = int(body.get("tokensConsumed") or 0)
        self.tokens_consumed += consumed
        logger.info("Keepa: %d token(s) used, %s left, refill %s/min", consumed, self.tokens_left, self.refill_rate)

    def _request(self, endpoint, params):
        what = f"keepa {endpoint}"

        def _do():
            # Never log params: they carry the API key.
            resp = requests.get(f"{BASE_URL}/{endpoint}", params=params, timeout=90)
            try:
                body = resp.json()
            except ValueError:
                body = {}
            self._note_tokens(body)
            if resp.status_code == 429:
                wait = min(MAX_WAIT_FOR_TOKENS, int((body.get("refillIn") or 60000) / 1000) + 2)
                logger.warning("%s: out of tokens - waiting %ds for the refill", what, wait)
                time.sleep(wait)
                raise TransientError(f"{what}: out of tokens")
            if resp.status_code >= 500:
                raise TransientError(f"{what}: server error {resp.status_code}")
            if resp.status_code != 200:
                err = body.get("error") if isinstance(body.get("error"), dict) else {}
                raise PermanentError(
                    f"{what}: HTTP {resp.status_code} {err.get('type') or ''} "
                    f"{err.get('message') or resp.text[:200]}".strip())
            return body

        return with_retry(_do, what=what, max_attempts=4)
