"""READ-ONLY (2026-12-11): which sheet rows match the given title keywords?

Built for the OPSS pimple-popper-toy removal: the regulator names a product
CLASS, not a brand, so the Brand-cell scan cannot find it. This prints every
row of every product tab whose Title contains any keyword (case-insensitive
substring), plus the row's Status and Sync Status, and writes title_skus.txt
(one SKU per line) and title_rows.csv as artifacts for the removal step.
Prints no cost cell and no supplier link (the Actions log is public).

Env: SHEET_NAME, KEYWORDS (separated by |), CATEGORIES (optional, separated
by |: a numeric Category ID matched exactly, anything else matched as a
case-insensitive substring of the Category / OnBuy Category Path cells - a
row matches on title OR category), TABS (optional, separated by |; empty =
product tab + Amazon + Germany when present), SHOW (max rows printed per
tab, default 400).
"""
import csv
import json
import os

import gspread
from oauth2client.service_account import ServiceAccountCredentials

import sheet_tabs
from retry_utils import with_retry

SHEET_NAME = os.getenv("SHEET_NAME") or "YRA_Full_Feed_Master"
KEYWORDS = [k.strip().lower() for k in (os.getenv("KEYWORDS") or "").split("|") if k.strip()]
CATEGORIES = [c.strip().lower() for c in (os.getenv("CATEGORIES") or "").split("|") if c.strip()]
CAT_IDS = {c for c in CATEGORIES if c.isdigit()}
CAT_SUBS = [c for c in CATEGORIES if not c.isdigit()]
TABS = [t.strip() for t in (os.getenv("TABS") or "").split("|") if t.strip()]
SHOW = int(os.getenv("SHOW") or "400")
EXTRA_TABS = ("Germany",)


def main():
    if not KEYWORDS and not CATEGORIES:
        raise SystemExit("KEYWORDS and CATEGORIES are both empty - nothing to scan for")
    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    book = with_retry(lambda: gspread.authorize(creds).open(SHEET_NAME), what="sheet open", max_attempts=3)
    if TABS:
        tabs = [book.worksheet(t) for t in TABS]
    else:
        tabs = [sheet_tabs.product_sheet(book)]
        for name in (sheet_tabs.AMAZON_TAB,) + EXTRA_TABS:
            try:
                tabs.append(book.worksheet(name))
            except Exception as exc:  # noqa: BLE001 - a book without that tab
                print(f"(no {name} tab: {str(exc)[:80]})")
    print(f"keywords: {', '.join(KEYWORDS) or '(none)'} | categories: {', '.join(CATEGORIES) or '(none)'} | tabs: {', '.join(t.title for t in tabs)}")

    hits = []
    for ws in tabs:
        rows = with_retry(lambda ws=ws: ws.get_all_records(head=1), what=f"read {ws.title}", max_attempts=3)
        shown = 0
        tab_hits = 0
        for i, row in enumerate(rows, start=2):
            title = str(row.get("Title") or "")
            low = title.lower()
            kw = next((k for k in KEYWORDS if k in low), "")
            cat_id = str(row.get("Category ID") or "").strip()
            cat_text = (str(row.get("Category") or "") + " | " + str(row.get("OnBuy Category Path") or "")).strip(" |")
            if not kw:
                if cat_id in CAT_IDS:
                    kw = f"cat:{cat_id}"
                else:
                    cl = cat_text.lower()
                    sub = next((c for c in CAT_SUBS if c in cl), "")
                    if not sub:
                        continue
                    kw = f"cat:{sub}"
            sku = str(row.get("SKU") or "").strip()
            tab_hits += 1
            hits.append({"tab": ws.title, "row": i, "sku": sku, "keyword": kw,
                         "status": str(row.get("Status") or ""), "sync": str(row.get("Sync Status") or ""),
                         "cat_id": cat_id, "category": cat_text[:100], "title": title[:160]})
            if shown < SHOW:
                print(f"{ws.title} row {i} | {sku or '(no SKU)'} | {kw} | {row.get('Status') or ''} | {title[:120]}")
                shown += 1
        print(f"[{ws.title}] {tab_hits} matching row(s) of {len(rows)}")

    skus = sorted({h["sku"] for h in hits if h["sku"]})
    print(f"TOTAL: {len(hits)} row(s), {len(skus)} unique SKU(s)")
    with open("title_skus.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(skus) + ("\n" if skus else ""))
    with open("title_rows.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["tab", "row", "sku", "keyword", "status", "sync", "cat_id", "category", "title"])
        w.writeheader()
        w.writerows(hits)


if __name__ == "__main__":
    main()
