"""The dashboard's product desk (2026-12-29): find products on the sheet, list the rows that are stuck, add products, correct one cell.

MODE
  find     QUERY = SKUs, OPCs, supplier links (commas or lines), or words of a title. Reads only.
  stuck    every row that cannot sell until somebody does something, by reason. Reads only.
  add      LINES = one product a line: a supplier link and a SKU, in either order. A line that would do harm is refused with its reason, the others go on.
  edit     one cell of one row: FIELD = Supplier URL, Category, Brand, Title - or SKU, only while the row has none.
           The row is named by TARGET = its SKU, or by TARGET = "row 123" with EXPECT_LINK = the link it must hold.

add and edit are trial runs unless DRY_RUN=no. Only the Google sheet is touched, never OnBuy: the store's own syncs create and update the listing,
so every guard they have still applies. New rows go below the last filled row, nothing is ever inserted or moved. Costs are never printed.
The answer is one line per thing: DESK {json}.
"""
import csv
import json
import os
import re

import gspread
from oauth2client.service_account import ServiceAccountCredentials

import keepa_client
import sheet_tabs
from retry_utils import with_retry
from row_cells import SHEET_NAME

HERE = os.path.dirname(os.path.abspath(__file__))
SHOW = {"title": "Title", "link": "Supplier URL", "brand": "Brand", "category": "Category", "price": "Selling Price (£)", "stock": "Stock", "opc": "OPC", "status": "Sync Status",
        "page": "Product URL", "active": "OnBuy Listing Active", "checked": "Last Checked Time", "synced": "Last OnBuy Sync", "image": "Image URL"}
EDITABLE = ("Supplier URL", "Category", "Brand", "Title", "SKU")
MAX_FOUND, MAX_STUCK, MAX_ADD = 40, 150, 200
SKU_RULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{5,59}")
# what the syncs write into Sync Status -> the reason, in the order they are tried
REASONS = (("duplicate", re.compile(r"already used on (?:row|the eBay tab)|SKU appears on|SKU is registered to", re.I)),
           ("brand", re.compile(r"^BRAND BLOCKED|brand is owned by|^Blocked brand", re.I)),
           ("category", re.compile(r"no matching OnBuy category", re.I)),
           ("dead_link", re.compile(r"listing unavailable", re.I)),
           ("refused", re.compile(r"^Failed", re.I)))


def supplier(url):
    u = str(url or "").strip().lower()
    return "eBay" if "ebay." in u else "Amazon" if "amazon." in u and keepa_client.parse_asin(url) else ""


def identity(url):
    """The supplier's product a link points at - the same rule the syncs use (generate_xml._supplier_identity)."""
    if supplier(url) == "Amazon":
        return f"amazon:{keepa_client.parse_asin(url)}"
    m = re.search(r"/itm/(?:[^/?#]+/)?(\d+)", str(url or "")) if supplier(url) == "eBay" else None
    v = re.search(r"[?&]var(?:iationId)?=(\d+)", str(url or ""))
    return "" if not m else f"ebay:{m.group(1)}" + (f":{v.group(1)}" if v else "")


def clean_link(url):
    """The link without the tracking behind it; the variation stays, it is part of the product."""
    ident = identity(url)
    if ident.startswith("amazon:"):
        host = re.search(r"amazon\.[a-z.]+", str(url).lower())
        return f"https://www.{host.group(0) if host else 'amazon.co.uk'}/dp/{ident[7:]}"
    if ident.startswith("ebay:"):
        parts = ident.split(":")
        host = re.search(r"ebay\.[a-z.]+", str(url).lower())
        return f"https://www.{host.group(0) if host else 'ebay.co.uk'}/itm/{parts[1]}" + (f"?var={parts[2]}" if len(parts) > 2 else "")
    return str(url or "").strip()


def clean_sku(value):
    return str(value or "").replace(",", "").strip()


class Tab:
    """One product tab as it is now."""

    def __init__(self, name, values, ws=None):
        self.name, self.ws, self.values = name, ws, values
        self.headers = [str(h).strip() for h in (values[0] if values else [])]
        self.ix = {}
        for i, h in enumerate(self.headers):
            if h:
                self.ix.setdefault(h, i)
        self.last = max([n for n, r in enumerate(values, 1) if any(str(c).strip() for c in r)] or [1])

    def cell(self, row, column):
        i, r = self.ix.get(column), self.values[row - 1]
        return str(r[i]).strip() if i is not None and i < len(r) else ""

    def rows(self):
        return range(2, self.last + 1)

    def view(self, row):
        out = {"tab": self.name, "row": row, "sku": clean_sku(self.cell(row, "SKU"))}
        out.update({k: self.cell(row, c)[:300] for k, c in SHOW.items()})
        out["link"] = clean_link(self.cell(row, "Supplier URL"))[:300]      # without the tracking: that alone was half of a long list
        return out


def find(tabs, query):
    """(the rows, how many there are in all). Exact names first; when nothing is named that way, every word must be in the title."""
    parts = [p.strip() for p in re.split(r"[\n,;]+", query) if p.strip()]
    exact = {clean_sku(p).lower() for p in parts}
    links = {i for i in (identity(p) for p in parts) if i}
    hits = [(t, n) for t in tabs for n in t.rows()
            if clean_sku(t.cell(n, "SKU")).lower() in exact or (t.cell(n, "OPC").lower() in exact and t.cell(n, "OPC")) or (links and identity(t.cell(n, "Supplier URL")) in links)]
    words = query.lower().split()
    if not hits and words and not links:
        hits = [(t, n) for t in tabs for n in t.rows() if all(w in t.cell(n, "Title").lower() for w in words)]
    return [t.view(n) for t, n in hits[:MAX_FOUND]], len(hits)


def reason_of(tab, n):
    sku, link, status = clean_sku(tab.cell(n, "SKU")), tab.cell(n, "Supplier URL"), tab.cell(n, "Sync Status")
    if link and not sku:
        return "no_sku"
    if sku and not link:
        return "no_link"
    if not sku:
        return ""
    return next((name for name, rule in REASONS if rule.search(status)), "")


def stuck(tabs):
    """{reason: [count, rows]}"""
    out = {}
    for t in tabs:
        for n in t.rows():
            why = reason_of(t, n)
            if why:
                slot = out.setdefault(why, [0, []])
                slot[0] += 1
                if len(slot[1]) < MAX_STUCK:
                    slot[1].append(t.view(n))
    return out


def read_line(line):
    """(link, SKU) of one pasted line, in either order; '' for a part that is not there."""
    link = next((w for w in line.split() if re.match(r"(https?://|www\.)", w, re.I)), "")
    rest = [clean_sku(w) for w in re.split(r"[\s;|]+", line.replace(link, " ")) if clean_sku(w)]
    return link, rest[0] if len(rest) == 1 else "" if not rest else " ".join(rest)


def plan_add(tabs, text, allow_double=False):
    """[{line, sku, link, tab, ok, why}] - what would happen to every pasted line."""
    by_name = {"eBay": tabs[0], "Amazon": tabs[1] if len(tabs) > 1 else None}
    links, skus = {}, {}
    for t in tabs:
        for n in t.rows():
            ident, sku = identity(t.cell(n, "Supplier URL")), clean_sku(t.cell(n, "SKU")).lower()
            if ident:
                links.setdefault(ident, f"{t.name} row {n}")
            if sku:
                skus.setdefault(sku, f"{t.name} row {n}")
    out = []
    for number, line in enumerate([x for x in text.splitlines() if x.strip()], 1):
        link, sku = read_line(line)
        kind, ident, why = supplier(link), identity(link), ""
        if number > MAX_ADD:
            why = f"only {MAX_ADD} products at a time: add the rest in a second go"
        elif not link:
            why = "there is no link on this line"
        elif not ident:
            why = "this is not an eBay or Amazon product link"
        elif by_name[kind] is None:
            why = "this store has no Amazon tab"
        elif not sku:
            why = "there is no SKU on this line: the sync leaves a row without one alone"
        elif not SKU_RULE.fullmatch(sku):
            why = f"'{sku[:40]}' cannot be a SKU"
        elif sku.lower() in skus:
            why = f"this SKU is already on {skus[sku.lower()]}"
        elif ident in links and not allow_double:
            why = f"this product is already on {links[ident]}"
        if not why:
            skus[sku.lower()], links[ident] = f"line {number}", f"line {number}"
        out.append({"line": number, "sku": sku, "link": clean_link(link) if link else line.strip()[:120], "tab": by_name[kind].name if kind and by_name.get(kind) else "", "ok": not why, "why": why})
    return out


def letter(n):
    s = ""
    while n >= 0:
        s, n = chr(n % 26 + 65) + s, n // 26 - 1
    return s


def write_new(tab, rows):
    """Put the rows below the last filled one, then read them back. -> the first row number."""
    first = tab.last + 1
    need = first + len(rows) - 1
    if tab.ws.row_count < need:
        with_retry(lambda: tab.ws.add_rows(need - tab.ws.row_count), what="add rows")
    cells = []
    for column, key in (("SKU", "sku"), ("Supplier URL", "link")):
        c = letter(tab.ix[column])
        cells.append({"range": f"{c}{first}:{c}{need}", "values": [[r[key]] for r in rows]})
    area = f"A{first}:{letter(len(tab.headers) - 1)}{need}"
    there = with_retry(lambda: tab.ws.get(area), what="look before writing")
    if any(str(v).strip() for r in there or [] for v in r):
        raise SystemExit("somebody is adding rows to the sheet right now - nothing was written, try again in a minute")
    with_retry(lambda: tab.ws.batch_update(cells, value_input_option="RAW"), what="write the new rows")
    c = letter(tab.ix["SKU"])
    back = [clean_sku(r[0]) if r else "" for r in with_retry(lambda: tab.ws.get(f"{c}{first}:{c}{need}"), what="read back")]
    if back != [r["sku"] for r in rows]:
        raise SystemExit(f"the sheet did not keep the new rows as written: look at {tab.name} rows {first} to {need}")
    return first


def categories(path=None):
    with open(path or os.path.join(HERE, "onbuy_categories_only.csv"), encoding="utf-8-sig", newline="") as fh:
        return {r["OnBuy Category Path"].strip().lower(): r["OnBuy Category Path"].strip() for r in csv.DictReader(fh)}


def plan_edit(tabs, target, field, value, expect_link="", known=None, allow_double=False):
    """(tab, row, old, new) or SystemExit with the reason."""
    value = value.strip()
    if field not in EDITABLE:
        raise SystemExit(f"{field!r} is not changed from here")
    if not value:
        raise SystemExit("the new value is empty")
    m = re.fullmatch(r"(.+?) row (\d+)", target.strip())
    if m:
        hits = [(t, int(m.group(2))) for t in tabs if t.name.lower() == m.group(1).lower() and 2 <= int(m.group(2)) <= t.last]
        hits = [(t, n) for t, n in hits if expect_link and identity(t.cell(n, "Supplier URL")) == identity(expect_link) != ""]
        if not hits:
            raise SystemExit("that row holds another product now: the rows have moved. Search again")
    else:
        hits = [(t, n) for t in tabs for n in t.rows() if clean_sku(t.cell(n, "SKU")).lower() == clean_sku(target).lower()]
    if len(hits) != 1:
        raise SystemExit("this SKU is not on the sheet" if not hits else f"this SKU is on {len(hits)} rows: correct that on the sheet first")
    tab, n = hits[0]
    old = tab.cell(n, field)
    if field == "SKU":
        if clean_sku(old):
            raise SystemExit("this row has a SKU already, and OnBuy knows the listing by it: it is not changed from here")
        if not SKU_RULE.fullmatch(clean_sku(value)):
            raise SystemExit(f"'{value[:40]}' cannot be a SKU")
        value = clean_sku(value)
        used = next((f"{t.name} row {k}" for t in tabs for k in t.rows() if clean_sku(t.cell(k, "SKU")).lower() == value.lower()), "")
        if used:
            raise SystemExit(f"this SKU is already on {used}")
    if field == "Supplier URL":
        want = "Amazon" if tab.name == sheet_tabs.AMAZON_TAB else "eBay"
        if supplier(value) != want or not identity(value):
            raise SystemExit(f"the {tab.name} tab needs an {want} product link")
        used = next((f"{t.name} row {k}" for t in tabs for k in t.rows() if (t, k) != (tab, n) and identity(t.cell(k, "Supplier URL")) == identity(value)), "")
        if used and not allow_double:
            raise SystemExit(f"this product is already on {used}")
        value = clean_link(value)
    if field == "Category":
        known = categories() if known is None else known
        if value.lower() not in known:
            raise SystemExit("OnBuy has no category with that name: choose one from the list")
        value = known[value.lower()]
    if len(value) > 500:
        raise SystemExit("the new value is too long")
    return tab, n, old, value


def write_cell(tab, n, field, new, sku, link):
    """Write one cell, but only while the row still holds the same product; then read it back."""
    a, b, c = (letter(tab.ix[x]) for x in ("SKU", "Supplier URL", field))
    now = with_retry(lambda: tab.ws.batch_get([f"{a}{n}", f"{b}{n}"]), what="look before writing")
    seen = [str(x[0][0]).strip() if x and x[0] else "" for x in now]
    if [clean_sku(seen[0]), seen[1]] != [sku, link]:
        raise SystemExit("the rows moved while this ran: nothing was written, try again")
    with_retry(lambda: tab.ws.batch_update([{"range": f"{c}{n}", "values": [[new]]}], value_input_option="RAW"), what="write the cell")
    back = with_retry(lambda: tab.ws.get(f"{c}{n}"), what="read back")
    if (str(back[0][0]).strip() if back and back[0] else "") != new:
        raise SystemExit("the sheet did not keep the new value")


def say(**what):
    print("DESK " + json.dumps(what, ensure_ascii=False), flush=True)


def open_tabs():
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(os.environ["GOOGLE_CREDENTIALS"]),
                                                             ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    book = with_retry(lambda: gspread.authorize(creds).open(SHEET_NAME), what="sheet open", max_attempts=3)
    sheets = [sheet_tabs.product_sheet(book)]
    try:
        sheets.append(book.worksheet(sheet_tabs.AMAZON_TAB))
    except gspread.exceptions.WorksheetNotFound:
        pass
    return [Tab(ws.title, with_retry(ws.get_all_values, what=f"read {ws.title}", max_attempts=3), ws) for ws in sheets]


def main():
    mode = (os.getenv("MODE") or "find").strip().lower()
    live = (os.getenv("DRY_RUN") or "yes").strip().lower() in ("no", "0", "false")
    double = (os.getenv("ALLOW_DUP_SUPPLIER_LINKS") or "").strip().lower() in ("1", "true", "yes", "on")
    if mode not in ("find", "stuck", "add", "edit"):
        raise SystemExit(f"unknown MODE {mode!r}")
    tabs = open_tabs()
    if mode == "find":
        query = (os.getenv("QUERY") or "").strip()
        if len(query) < 3:
            raise SystemExit("type at least three characters")
        rows, total = find(tabs, query)
        for r in rows:
            say(kind="row", **r)
        say(kind="end", total=total, shown=len(rows))
    elif mode == "stuck":
        for why, (count, rows) in stuck(tabs).items():
            say(kind="reason", reason=why, count=count, allowed=why == "duplicate" and double)
            for r in rows:
                say(kind="stuck", reason=why, **r)
        say(kind="end", rows=sum(t.last - 1 for t in tabs))
    elif mode == "add":
        plan = plan_add(tabs, os.getenv("LINES") or "", double)
        good = [p for p in plan if p["ok"]]
        if not plan:
            raise SystemExit("there is nothing to add: paste one product a line")
        for p in plan:
            say(kind="line", **p)
        first = {t.name: write_new(t, [p for p in good if p["tab"] == t.name]) for t in tabs if any(p["tab"] == t.name for p in good)} if live else {}
        say(kind="end", ok=len(good), refused=len(plan) - len(good), written=live and bool(good), first=first)
    else:
        tab, n, old, new = plan_edit(tabs, os.getenv("TARGET") or "", (os.getenv("FIELD") or "").strip(), os.getenv("VALUE") or "", os.getenv("EXPECT_LINK") or "", allow_double=double)
        field = os.environ["FIELD"].strip()
        if live and old != new:
            write_cell(tab, n, field, new, clean_sku(tab.cell(n, "SKU")), tab.cell(n, "Supplier URL"))
        say(kind="edit", tab=tab.name, row=n, sku=clean_sku(tab.cell(n, "SKU")), field=field, old=old[:300], new=new, written=live and old != new)


if __name__ == "__main__":
    main()
