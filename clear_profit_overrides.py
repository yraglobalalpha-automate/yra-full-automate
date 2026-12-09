"""Clear accidental per-row Profit % overrides so the schedule prices the rows again.

A Profit % cell the automation cannot vouch for freezes the row at that profit
forever (resolve_pct_cell reads it as a manual override and even_margins skips
it). Most of these are not typed by a person: they are the automation's own
"really earned" fractional values (_shown_profit) whose mirror record was lost.

DRY RUN by default: lists every override cell with its value and class.
APPLY=yes first copies the affected rows' key cells to a backup tab, then
BLANKS the Profit % cell - the next sync visit (or an even_margins apply)
reprices the row from the store's PROFIT_SCHEDULE.

ONLY_FRACTIONAL=yes (default): only values with decimals are cleared (25.326,
18.70...). A whole number (25, 30) could be a person's deliberate override -
those are listed but kept unless ONLY_FRACTIONAL=no.
"""
import datetime
import json
import os

import gspread
from oauth2client.service_account import ServiceAccountCredentials

SHEET_NAME = os.getenv("SHEET_NAME") or "YRA_Full_Feed_Master"
TAB = os.getenv("TAB") or "Amazon"
APPLY = (os.getenv("APPLY") or "").strip().lower() in ("1", "yes", "true")
ONLY_FRACTIONAL = (os.getenv("ONLY_FRACTIONAL") or "yes").strip().lower() in ("1", "yes", "true")
# The automation's own values: never overrides, never touched.
AUTO_VALUES = [float(x) for x in (os.getenv("AUTO_VALUES") or "0,15,20,30").split(",")]


def _num(text):
    s = str(text if text is not None else "").replace("%", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _a1col(n):
    out = ""
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def main():
    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    book = gspread.authorize(creds).open(SHEET_NAME)
    ws = book.worksheet(TAB)
    values = ws.get_all_values()
    header = [str(h).strip() for h in values[0]]
    ix = {h: i for i, h in enumerate(header)}
    for need in ("SKU", "Profit %"):
        if need not in ix:
            raise SystemExit(f"tab {TAB!r} has no {need!r} column - wrong tab?")
    c_sku, c_profit = ix["SKU"], ix["Profit %"]
    c_title, c_price = ix.get("Title"), ix.get("Selling Price (£)")

    plan, kept_whole = [], []
    for n, r in enumerate(values[1:], start=2):
        sku = str(r[c_sku]).replace(",", "").strip() if c_sku < len(r) else ""
        if not sku:
            continue
        raw = str(r[c_profit]).strip() if c_profit < len(r) else ""
        v = _num(raw)
        if raw == "" or v is None:
            continue
        if any(abs(v - a) <= 0.005 for a in AUTO_VALUES):
            continue
        rec = {"n": n, "sku": sku, "value": raw,
               "title": (str(r[c_title])[:44] if c_title is not None and c_title < len(r) else ""),
               "price": (str(r[c_price]) if c_price is not None and c_price < len(r) else "")}
        if ONLY_FRACTIONAL and abs(v - round(v)) <= 0.005:
            kept_whole.append(rec)
        else:
            plan.append(rec)

    print(f"tab {TAB!r}: {len(values) - 1} row(s); override Profit % cells to clear: {len(plan)}, "
          f"whole-number kept (possible deliberate): {len(kept_whole)}")
    for rec in plan:
        print(f"  CLEAR row {rec['n']} SKU {rec['sku']} {rec['title']!r}: Profit % {rec['value']} | price {rec['price']}")
    for rec in kept_whole:
        print(f"  KEEP  row {rec['n']} SKU {rec['sku']} {rec['title']!r}: Profit % {rec['value']} (whole number - his call)")
    if not APPLY:
        print("DRY RUN - nothing written. Re-run with apply=yes to clear.")
        return
    if not plan:
        print("nothing to clear.")
        return

    label = f"Profit overrides cleared {datetime.date.today().isoformat()}"
    name = label
    k = 2
    existing = {w.title for w in book.worksheets()}
    while name in existing:
        name = f"{label} ({k})"
        k += 1
    bk = book.add_worksheet(title=name, rows=len(plan) + 2, cols=6)
    bk.update("A1", [["Tab", "Row", "SKU", "Title", "Profit % (cleared)", "Selling Price (£)"]] +
              [[TAB, rec["n"], rec["sku"], rec["title"], rec["value"], rec["price"]] for rec in plan],
              value_input_option="RAW")
    print(f"backup tab {name!r}: {len(plan)} row(s)")

    col = _a1col(c_profit + 1)
    data = [{"range": f"{col}{rec['n']}", "values": [[""]]} for rec in plan]
    for i in range(0, len(data), 400):
        ws.batch_update(data[i:i + 400], value_input_option="RAW")
    print(f"CLEARED {len(plan)} Profit % cell(s) on {TAB!r}. Next: even_margins apply (or the next sync visit) reprices them on the schedule.")


if __name__ == "__main__":
    main()
