"""One-off (2026-12-03): the Amazon tab's A1 header was overwritten by hand ('401234456791' instead of 'SKU').

Compares the CURRENT Amazon column A against the same column in a clean Drive revision, cell by cell.
Writes nothing unless CONFIRM=fix AND the only difference is A1 itself (same row count, every data cell equal):
then restores A1 to the header the revision had ('SKU'). Env: REVISION (clean revision id), CONFIRM.
"""
import io
import os
import sys

import openpyxl

import restore_sku_column as rsc
from retry_utils import with_retry


def canon(v):
    if v is None:
        return ""
    s = str(v).strip()
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s.replace(",", "")


def main():
    rev_id = os.environ["REVISION"].strip()
    creds, gc = rsc._clients()
    book = with_retry(lambda: gc.open(rsc.SHEET_NAME), what="sheet open", max_attempts=3)
    revs = {r["id"]: r for r in rsc.list_revisions(creds, book.id)}
    if rev_id not in revs:
        raise SystemExit(f"revision {rev_id!r} not found")
    r = revs[rev_id]
    print(f"clean revision {rev_id}: {r['modifiedTime']} by {rsc.who(r)}")

    wb = openpyxl.load_workbook(io.BytesIO(rsc.fetch_export(creds, r)), read_only=True, data_only=True)
    tab = (os.getenv("TAB") or "Amazon").strip()
    old_a = [canon(row[0]) for row in wb[tab].iter_rows(min_col=1, max_col=1, values_only=True)]
    while old_a and not old_a[-1]:
        old_a.pop()

    ws = book.worksheet(tab)
    cur_a = [canon(v) for v in with_retry(lambda: ws.col_values(1), what="read column A", max_attempts=3)]
    while cur_a and not cur_a[-1]:
        cur_a.pop()

    print(f"column A: revision {len(old_a)} cells, current {len(cur_a)} cells")
    print(f"A1 then {old_a[0]!r} | A1 now {cur_a[0]!r}")
    n = max(len(old_a), len(cur_a))
    diffs = [i + 1 for i in range(n)
             if (old_a[i] if i < len(old_a) else "") != (cur_a[i] if i < len(cur_a) else "")]
    print(f"cells that differ: {len(diffs)}" + (f" -> rows {diffs[:30]}" + (" ..." if len(diffs) > 30 else "") if diffs else ""))
    for i in diffs[:10]:
        print(f"  row {i}: then {(old_a[i-1] if i-1 < len(old_a) else '')!r} now {(cur_a[i-1] if i-1 < len(cur_a) else '')!r}")

    only_a1 = diffs == [1] and old_a[0] == "SKU"
    if not only_a1:
        print("NOT a lone-A1 overwrite - fix refused; look at the diff above")
        sys.exit(0 if not diffs else 1)
    if (os.getenv("CONFIRM") or "").strip().lower() != "fix":
        print("CHECK ONLY: the single difference is A1; re-run with confirm=fix to restore A1='SKU'")
        return
    ws.update_acell("A1", "SKU")
    back = ws.acell("A1").value
    print(f"A1 after write: {back!r}")
    if back != "SKU":
        raise SystemExit("write did not stick")
    print(f"FIXED: {tab}!A1 restored to 'SKU' (value from the clean revision)")


if __name__ == "__main__":
    main()
