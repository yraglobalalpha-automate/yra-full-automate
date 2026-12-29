"""product_desk.py: find, stuck, add, edit - on made-up tabs; nothing here opens a sheet."""
import json
from pathlib import Path

import pytest
import yaml

import brand_denylist
import product_desk as pd

HEAD = ["SKU", "Supplier URL", "Title", "Brand", "Category", "Stock", "OPC", "Sync Status"]
EBAY = [HEAD,
        ["1,234,567,890,128", "https://www.ebay.co.uk/itm/111111111111?var=5", "Blue Kettle 1.7L", "Acme", "Home", "2", "PABC123", "Synced"],
        ["", "https://www.ebay.co.uk/itm/222222222222", "Red kettle", "", "", "", "", ""],
        ["SKU-000003", "", "Lamp", "", "", "0", "", ""],
        ["SKU-000004", "https://www.ebay.co.uk/itm/333333333333", "Chair", "Vida", "", "0", "", "Failed: no matching OnBuy category - fill in the Category column"],
        ["", "", "", "", "", "", "", ""],
        ["SKU-000005", "https://www.ebay.co.uk/itm/444444444444", "Desk", "", "", "0", "", "Skipped: eBay listing unavailable - replace or remove the link"],
        ["", "", "", "", "", "", "", ""]]
AMAZON = [HEAD,
          ["SKU-000010", "https://www.amazon.co.uk/dp/B0ABCDEFGH", "Kettle, blue", "Acme", "Home", "1", "PXYZ999", "BRAND BLOCKED (2026-12-01) - OnBuy says"],
          ["SKU-000011", "https://www.amazon.co.uk/dp/B0ABCDEFGH", "Kettle", "Acme", "", "0", "", "Failed: ASIN B0ABCDEFGH is already used on row 2 - one Amazon product per"]]


class Sheet:
    """A worksheet in memory that understands the few calls the desk makes."""
    def __init__(self, values, grid=None):
        self.v, self.row_count, self.batches = [list(r) for r in values], grid or len(values), []

    def _span(self, a1):
        import re
        a, b = (a1.split(":") + [a1])[:2]
        (c1, r1), (c2, r2) = [(ord(m.group(1)) - 65, int(m.group(2)) - 1) for m in (re.fullmatch(r"([A-Z])(\d+)", x) for x in (a, b))]
        return r1, r2, c1, c2

    def get(self, a1):
        r1, r2, c1, c2 = self._span(a1)
        return [r[c1:c2 + 1] for r in self.v[r1:r2 + 1]]

    def batch_get(self, spans):
        return [self.get(s) for s in spans]

    def add_rows(self, n):
        self.row_count += n

    def batch_update(self, cells, value_input_option=None):
        assert value_input_option == "RAW"                          # typed in, a 13-digit SKU would turn into 1.23E+12
        self.batches.append(cells)
        for c in cells:
            r1, r2, c1, _ = self._span(c["range"])
            assert r2 < self.row_count
            while len(self.v) <= r2:
                self.v.append([""] * len(HEAD))
            for k, row in enumerate(c["values"]):
                self.v[r1 + k][c1] = row[0]


@pytest.fixture
def tabs():
    return [pd.Tab("Sheet1", EBAY, Sheet(EBAY)), pd.Tab("Amazon", AMAZON, Sheet(AMAZON))]


@pytest.mark.parametrize("query,rows", [("1234567890128", [("Sheet1", 2)]), ("pabc123", [("Sheet1", 2)]), ("https://www.amazon.co.uk/Kettle/dp/B0ABCDEFGH?th=1", [("Amazon", 2), ("Amazon", 3)]),
                                        ("blue kettle", [("Sheet1", 2), ("Amazon", 2)]), ("SKU-000003, SKU-000010", [("Sheet1", 4), ("Amazon", 2)]), ("no such thing", [])])
def test_find(tabs, query, rows):
    found, total = pd.find(tabs, query)
    assert [(r["tab"], r["row"]) for r in found] == rows and total == len(rows)


def test_nothing_shown_carries_a_cost(tabs):
    assert not any("cost" in c.lower() for c in pd.SHOW.values())


def test_stuck_rows_by_reason(tabs):
    got = {k: [(r["tab"], r["row"]) for r in rows] for k, (n, rows) in pd.stuck(tabs).items()}
    assert got == {"no_sku": [("Sheet1", 3)], "no_link": [("Sheet1", 4)], "category": [("Sheet1", 5)], "dead_link": [("Sheet1", 7)], "brand": [("Amazon", 2)], "duplicate": [("Amazon", 3)]}


def test_add_judges_every_line(tabs):
    plan = pd.plan_add(tabs, "\n".join([
        "https://www.ebay.co.uk/itm/Some-Name/555555555555?hash=x&var=77 9988776655443",
        "SKU-NEW-01\thttps://www.amazon.co.uk/gp/product/B0ZZZZZZZZ/ref=abc",
        "", "https://www.ebay.co.uk/itm/111111111111?var=5 SKU-NEW-02", "https://www.ebay.co.uk/itm/111111111111?var=6 SKU-NEW-03", "https://www.ebay.co.uk/itm/666666666666 1,234,567,890,128",
        "https://www.aliexpress.com/item/1.html SKU-NEW-04", "https://www.ebay.co.uk/itm/777777777777", "SKU-NEW-05", "https://www.ebay.co.uk/itm/555555555555?var=77 SKU-NEW-06", "https://www.ebay.co.uk/itm/888888888888 9988776655443"]))
    assert [p["ok"] for p in plan] == [True, True, False, True, False, False, False, False, False, False]
    assert (plan[0]["link"], plan[0]["sku"], plan[0]["tab"]) == ("https://www.ebay.co.uk/itm/555555555555?var=77", "9988776655443", "Sheet1")
    assert (plan[1]["link"], plan[1]["tab"]) == ("https://www.amazon.co.uk/dp/B0ZZZZZZZZ", "Amazon")
    why = [p["why"] for p in plan]
    assert "already on Sheet1 row 2" in why[2] and "SKU is already on Sheet1 row 2" in why[4] and "not an eBay or Amazon" in why[5] and "no SKU" in why[6] and "no link" in why[7] and "line 1" in why[8] and "line 1" in why[9]


def test_a_store_that_lists_doubles_may_add_one(tabs):
    line = "https://www.ebay.co.uk/itm/111111111111?var=5 SKU-NEW-02"
    assert not pd.plan_add(tabs, line)[0]["ok"] and pd.plan_add(tabs, line, allow_double=True)[0]["ok"]


def test_new_rows_go_below_the_last_filled_one_and_nothing_else_changes(tabs):
    tab = tabs[0]
    before = [list(r) for r in tab.ws.v]
    assert pd.write_new(tab, [{"sku": "9988776655443", "link": "L1"}, {"sku": "SKU-B", "link": "L2"}]) == 8
    assert tab.ws.v[:7] == before[:7] and tab.ws.v[7][:2] == ["9988776655443", "L1"] and tab.ws.v[8][:2] == ["SKU-B", "L2"] and tab.ws.row_count == 9


def test_a_row_that_filled_up_meanwhile_is_never_written_over(tabs):
    tab = tabs[0]
    tab.ws.v[7][2] = "typed by somebody"
    with pytest.raises(SystemExit, match="adding rows"):
        pd.write_new(tab, [{"sku": "SKU-B", "link": "L2"}])
    assert not tab.ws.batches


CATS = {"home > lamps": "Home > Lamps"}


@pytest.mark.parametrize("target,field,value,link,said", [
    ("SKU-000004", "Stock", "5", "", "not changed from here"), ("SKU-000004", "Category", "Nope", "", "no category"), ("SKU-000004", "SKU", "SKU-1234", "", "has a SKU already"),
    ("SKU-000004", "Supplier URL", "https://www.amazon.co.uk/dp/B0ZZZZZZZZ", "", "needs an eBay"), ("SKU-000004", "Supplier URL", "https://www.ebay.co.uk/itm/444444444444", "", "already on Sheet1 row 7"),
    ("SKU-999999", "Brand", "X", "", "not on the sheet"), ("Sheet1 row 3", "SKU", "SKU-NEW-1", "https://www.ebay.co.uk/itm/999999999999", "rows have moved"), ("Sheet1 row 3", "SKU", "SKU-NEW-1", "", "rows have moved"),
    ("Sheet1 row 3", "SKU", "SKU-000010", "https://www.ebay.co.uk/itm/222222222222", "already on Amazon row 2"), ("SKU-000004", "Brand", "  ", "", "empty")])
def test_an_edit_that_would_do_harm_is_refused(tabs, target, field, value, link, said):
    with pytest.raises(SystemExit, match=said):
        pd.plan_edit(tabs, target, field, value, link, known=CATS)


def test_good_edits(tabs):
    tab, n, old, new = pd.plan_edit(tabs, "SKU-000004", "Category", "home > LAMPS", known=CATS)
    assert (tab.name, n, old, new) == ("Sheet1", 5, "", "Home > Lamps")
    pd.write_cell(tab, n, "Category", new, "SKU-000004", "https://www.ebay.co.uk/itm/333333333333")
    assert tab.ws.v[4][4] == "Home > Lamps" and sum(len(b) for b in tab.ws.batches) == 1
    tab, n, old, new = pd.plan_edit(tabs, "Sheet1 row 3", "SKU", "5,012,345,678,900", "https://www.ebay.co.uk/itm/222222222222")
    assert (n, old, new) == (3, "", "5012345678900")
    assert pd.plan_edit(tabs, "SKU-000005", "Supplier URL", "https://www.ebay.co.uk/itm/Desk/999999999999?x=1")[3] == "https://www.ebay.co.uk/itm/999999999999"


def test_an_edit_stops_when_the_rows_moved(tabs):
    tab = tabs[0]
    tab.ws.v.insert(1, ["OTHER"] + [""] * 7)
    with pytest.raises(SystemExit, match="rows moved"):
        pd.write_cell(tab, 5, "Brand", "X", "SKU-000004", "https://www.ebay.co.uk/itm/333333333333")
    assert not tab.ws.batches


def test_a_trial_run_writes_nothing(tabs, monkeypatch, capsys):
    monkeypatch.setattr(pd, "open_tabs", lambda: tabs)
    monkeypatch.setenv("LINES", "https://www.ebay.co.uk/itm/555555555555 9988776655443")
    monkeypatch.setenv("MODE", "add")
    for dry, written in (("yes", False), ("", False), ("no", True)):
        monkeypatch.setenv("DRY_RUN", dry)
        pd.main()
        end = json.loads(capsys.readouterr().out.strip().splitlines()[-1][5:])
        assert end["written"] is written and bool(tabs[0].ws.batches) is written


def test_the_real_category_list_reads():
    assert len(pd.categories()) > 1000


def test_the_job_files_pass_every_choice_and_only_the_edit_waits_for_the_syncs():
    flows = Path(pd.HERE) / ".github" / "workflows"
    for name, group in (("product_find", None), ("product_add", "product-desk"), ("product_edit", "onbuy-api")):
        doc = yaml.safe_load((flows / f"{name}.yml").read_text(encoding="utf-8"))
        env = doc["jobs"][name.split("_")[1]]["steps"][-1]["env"]
        inputs = (doc.get("on") or doc.get(True))["workflow_dispatch"]["inputs"]
        assert {f"${{{{ inputs.{k} }}}}" for k in inputs} <= set(env.values()) and (doc.get("concurrency") or {}).get("group") == group


# ---- the blocked brands a person keeps on the dashboard ------------------------------------------------------------------------------------------
def test_the_dashboards_brand_list_replaces_the_file(tmp_path, monkeypatch):
    monkeypatch.delenv("BLOCKED_BRANDS", raising=False)
    own, ours = tmp_path / "brand_denylist.txt", tmp_path / "blocked_brands.txt"
    own.write_text("Hisense\n", encoding="utf-8")
    monkeypatch.setattr(brand_denylist, "DENYLIST_FILE", str(own))
    monkeypatch.setattr(brand_denylist, "DASHBOARD_FILE", str(ours))
    assert [n for n, _ in brand_denylist.load()] == ["Hisense"]
    ours.write_text("# from the dashboard\nHomcom\nLancome | Lancôme\n", encoding="utf-8")
    assert [n for n, _ in brand_denylist.load()] == ["Homcom", "Lancome"]
    assert [n for n, _ in brand_denylist.load(env_value="Zara")] == ["Zara"] and [n for n, _ in brand_denylist.load(path=str(own))] == ["Hisense"]
