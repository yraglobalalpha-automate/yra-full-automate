"""Order guard (2026-12-14): the SKU walk over one OnBuy order payload."""
import order_guard


def test_order_skus_finds_nested_and_repeated_products():
    order = {
        "order_id": "X1",
        "products": [
            {"sku": "GTV-1", "name": "Widget", "quantity": 1,
             "detail": {"sku": "GTV-1", "quantity": 1}},        # repeated inner dict
            {"sku": "GTV-2", "quantity": 2},
        ],
        "buyer": {"name": "ignored - no sku"},
    }
    assert order_guard.order_skus(order) in (["GTV-1", "GTV-2"], ["GTV-2", "GTV-1"])


def test_order_skus_ignores_sku_dicts_without_product_markers():
    assert order_guard.order_skus({"sku": "BARE", "foo": 1}) == []
    assert order_guard.order_skus({}) == []


def test_amazon_row_fields_reads_the_real_column_name_supplier_url():
    """2026-12-16: the sheets use 'Supplier URL' - 'Supplier Link' matched nothing and the
    Kidoomi Fitbit order slipped past the guard. Both names must work forever."""
    row = {"SKU": "801585553826", "Supplier URL": "https://www.amazon.co.uk/Fitbit-Activity/dp/B0C1234567",
           "Stock": "2", "Selling Price (£)": "171.16"}
    assert order_guard.amazon_row_fields(row) == ("801585553826", "B0C1234567", 2, 171.16)
    legacy = dict(row)
    legacy["Supplier Link"] = legacy.pop("Supplier URL")
    assert order_guard.amazon_row_fields(legacy) == ("801585553826", "B0C1234567", 2, 171.16)
    assert order_guard.amazon_row_fields({"SKU": "X", "Supplier URL": "https://www.ebay.co.uk/itm/1"}) is None
