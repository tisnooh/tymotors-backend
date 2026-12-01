"""Pricing contract checks; all persistence and Stripe calls are isolated mocks."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import server
from app.schemas import ProductInput, ProductUpdateInput, SupplierData
from app.services.email_templates import _money, order_event
from seed_data import PRODUCTS
from tests.test_security_and_catalog import active_product_payload
from tests.test_test_catalog import draft


@pytest.mark.parametrize("price", [9, 29, 49, 79, 149, 199, 299, 499, 999, 99999])
def test_standard_sale_prices_accept_whole_euros_ending_in_nine(price):
    assert ProductInput.model_validate({**active_product_payload(), "price": price}).price == price
    assert ProductUpdateInput(price=price).price == price


@pytest.mark.parametrize("price", [0, 1, 120, 280, 350, 490, 29.99, 299.01, 299.999, float("nan"), float("inf")])
def test_standard_sale_prices_reject_nonconforming_amounts(price):
    with pytest.raises(ValidationError):
        ProductInput.model_validate({**active_product_payload(), "price": price})
    with pytest.raises(ValidationError):
        ProductUpdateInput(price=price)


def test_supplier_costs_and_partial_updates_keep_their_own_precision():
    assert SupplierData(cost_price=16.57, shipping_cost=7.95).shipping_cost == 7.95
    assert ProductUpdateInput(stock=0).model_fields_set == {"stock"}


def test_partial_legacy_edit_does_not_require_or_silently_change_price(monkeypatch):
    legacy = {**active_product_payload(), "id": "legacy-product", "price": 350, "status": "draft", "is_verified": False}
    monkeypatch.setattr(server.catalog, "product_by", AsyncMock(return_value=legacy))
    save = AsyncMock(return_value={"id": "legacy-product"})
    monkeypatch.setattr(server.catalog, "write_product_atomic", save)
    asyncio.run(server.update_product("legacy-product", ProductUpdateInput(stock=0), {"id": "admin"}))
    saved = save.call_args.args[0]
    assert saved.price == 350
    assert saved.stock == 0
    assert saved.status == "draft"


@pytest.mark.parametrize("method,path,payload", [
    ("post", "/api/admin/products", {**active_product_payload(), "price": 299.99}),
    ("put", "/api/admin/products/fixture", {"price": 350}),
])
def test_admin_api_rejects_nonconforming_prices_before_any_write(monkeypatch, method, path, payload):
    monkeypatch.setitem(server.app.dependency_overrides, server.require_admin, lambda: {"id": "admin"})
    save = AsyncMock()
    monkeypatch.setattr(server.catalog, "write_product_atomic", save)
    response = TestClient(server.app).request(method, path, json=payload)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "price"]
    save.assert_not_awaited()


def test_seed_catalogue_has_only_conforming_prices_and_no_promotions():
    assert len(PRODUCTS) == 40
    for product in PRODUCTS:
        assert float(product["price"]).is_integer() and int(product["price"]) % 10 == 9, product["slug"]
        assert product["compare_at_price"] is None
        assert product["status"] == "draft" and product["stock"] == 0


@pytest.mark.parametrize("cents,expected", [(29900, "299\u00a0€"), (129900, "1\u202f299\u00a0€"),
                                         (795, "7,95\u00a0€"), (101, "1,01\u00a0€"),
                                         (-1395, "-13,95\u00a0€"), (0, "0\u00a0€")])
def test_email_prices_use_french_format_without_losing_real_cents(cents, expected):
    assert _money(cents, "EUR") == expected


def test_order_email_keeps_snapshotted_historical_prices_and_precise_totals():
    content = order_event("order_confirmation", {"order_number": "TY-TEST", "subtotal_cents": 29999,
        "shipping_amount_cents": 795, "tax_amount_cents": 1234, "total_cents": 32028, "currency": "EUR"},
        [{"product_name": "Historical item", "quantity": 1, "unit_amount_cents": 29999}], "https://example.com/order")
    for amount in ("299,99\u00a0€", "7,95\u00a0€", "12,34\u00a0€", "320,28\u00a0€"):
        assert amount in content.html and amount in content.text


def test_checkout_passes_authoritative_cents_quantity_shipping_and_coupon_to_stripe(monkeypatch):
    monkeypatch.setattr(server, "settings", replace(server.settings, stripe_mode="test", test_catalog_enabled=True,
        public_test_checkout_enabled=True, shipping_rate_cents=795, free_shipping_threshold_cents=100000))
    monkeypatch.setattr(server, "checkout_attempts", {})
    create = AsyncMock(return_value=SimpleNamespace(id="cs_test_pricing", url="https://checkout.stripe.com/test"))
    coupon = AsyncMock(return_value=SimpleNamespace(id="coupon_test_pricing"))
    monkeypatch.setattr(server, "stripe_client", SimpleNamespace(v1=SimpleNamespace(
        checkout=SimpleNamespace(sessions=SimpleNamespace(create_async=create)),
        coupons=SimpleNamespace(create_async=coupon))))
    monkeypatch.setattr(server, "_cart_for", AsyncMock(return_value={"id": "cart"}))
    monkeypatch.setattr(server, "_cart_response", AsyncMock(return_value={"currency": "EUR", "items": [
        draft(quantity=2, test_purchase=True, price_cents=27900, price=0.01)]}))
    insert = AsyncMock(side_effect=[[{"id": "order_test_pricing", "order_number": "TY-TEST"}], []])
    monkeypatch.setattr(server.db, "insert", insert)
    monkeypatch.setattr(server.db, "update", AsyncMock(return_value=[{"id": "order_test_pricing"}]))
    promotion = AsyncMock(return_value={"discount_cents": 1395})
    monkeypatch.setattr(server.db, "rpc", promotion)
    response = TestClient(server.app).post("/api/create-checkout-session?promotion_code=TEST5",
        headers={"X-Session-Id": "isolated_premium_pricing_checkout"})
    assert response.status_code == 200, response.text
    params = create.call_args.kwargs["params"]
    assert params["line_items"][0]["price_data"]["unit_amount"] == 27900
    assert params["line_items"][0]["quantity"] == 2
    assert params["line_items"][1]["price_data"]["unit_amount"] == 795
    assert params["discounts"] == [{"coupon": "coupon_test_pricing"}]
    assert coupon.call_args.kwargs["params"]["amount_off"] == 1395
    order = insert.call_args_list[0].args[1]
    assert (order["subtotal_cents"], order["shipping_amount_cents"], order["tax_amount_cents"], order["total_cents"]) == (55800, 795, 0, 56595)
    assert insert.call_args_list[1].args[1][0]["unit_amount_cents"] == 27900
    assert order["is_test"] is True
    assert "automatic_tax" not in params
