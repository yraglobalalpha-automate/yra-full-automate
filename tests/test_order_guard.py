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
