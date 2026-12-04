from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

import server
from app.soyintech_direct import PILOT_SKU, prepare_direct_draft
from tests.test_admin_api import ADMIN, CUSTOMER, client


def dossier():
    order = {"id": ADMIN, "order_number": "TY-FIXTURE", "updated_at": "2026-12-04T10:00:00Z",
             "payment_status": "paid", "is_test": False, "sales_channel": "website",
             "fulfillment_status": "unfulfilled", "requires_compatibility_review": False,
             "customer_name": "Test Recipient", "customer_phone": "+33 6 12 34 56 78",
             "shipping_address": {"line1": "Test Street", "line2": "Apartment 1", "city": "Paris",
                                  "postal_code": "75001", "country": "FR"}}
    item = {"id": "item-fixture", "product_id": CUSTOMER, "product_name": "Mirror pair",
            "sku": PILOT_SKU, "quantity": 2, "compatibility_result": {"status": "compatible"},
            "selected_vehicle": {"brand_slug": "bmw", "chassis": "F30", "year": 2016, "body_type": "sedan"}}
    supplier = {"id": "supplier-fixture", "status": "approved", "updated_at": "2026-12-04T10:01:00Z"}
    source = {"order_item_id": item["id"], "product_id": CUSTOMER, "supplier_order_id": supplier["id"],
              "sku": PILOT_SKU, "quantity": 2, "supplier_name": "Soyintech", "supplier_reference": "MR3BF2021"}
    return [order, [item], supplier, [source]]


def codes(result):
    return {entry["code"] for entry in result["blockers"]}


def test_ready_draft_is_manual_and_has_no_price_or_side_effect_claim():
    args = dossier()
    args[0]["private_provider_token"] = "private-value-not-for-export"
    before = deepcopy(args)
    result = prepare_direct_draft(*args)
    assert args == before
    assert result == prepare_direct_draft(*args)
    assert result["status"] == "ready_for_manual_export" and result["can_export"] is True
    assert result["can_order"] is result["connected"] is result["sent"] is False
    assert result["recipient"]["email"] == "nicy@soyintech.cn"
    for text in ("2 pair(s)", "MR3BF2021", PILOT_SKU, "Test Recipient", "Test Street", "75001 Paris",
                 "+33 6 12 34 56 78", "carrier and tracking", "retain all legally required customs"):
        assert text in result["draft"]["text"]
    assert "42" not in result["draft"]["text"]
    assert "unit_cost_cents" not in str(result)
    assert "private-value-not-for-export" not in str(result)


@pytest.mark.parametrize("field,value,code", [
    ("is_test", True, "test_order_excluded"), ("is_test", None, "test_order_excluded"),
    ("sales_channel", "diagnostic", "test_order_excluded"),
    ("payment_status", "unpaid", "payment_not_confirmed"),
    ("fulfillment_status", "shipped", "order_not_dispatchable"),
    ("status", "cancelled", "order_not_dispatchable"),
    ("requires_compatibility_review", True, "compatibility_review_required"),
    ("customer_name", "", "shipping_address_incomplete"),
    ("customer_phone", None, "shipping_phone_required"),
    ("shipping_address", {"country": "DE"}, "destination_not_verified"),
    ("shipping_address", {"country": "FR", "postal_code": "750", "line1": "Test", "city": "Paris"}, "shipping_address_incomplete"),
    ("shipping_address", {"country": "FR", "postal_code": "75001", "line1": "Test\nExtra", "city": "Paris"}, "shipping_address_incomplete"),
])
def test_ineligible_order_returns_blocked_preview(field, value, code):
    args = dossier()
    args[0][field] = value
    result = prepare_direct_draft(*args)
    assert code in codes(result)
    assert result["can_export"] is False and "BLOCKED" in result["draft"]["text"]


@pytest.mark.parametrize("field,value", [("chassis", "F32"), ("year", 2012), ("year", 2019),
                                         ("body_type", "coupe"), ("body_type", None)])
def test_only_exact_f30_saloon_2013_2018_fitment_is_supported(field, value):
    args = dossier()
    args[1][0]["selected_vehicle"][field] = value
    assert "pilot_fitment_not_confirmed" in codes(prepare_direct_draft(*args))


def test_wrong_sku_reference_or_legacy_supplier_is_not_reinterpreted():
    args = dossier()
    args[1][0]["sku"] = "OTHER-SKU"
    args[3][0].update(supplier_name="GZTM", supplier_reference=None)
    result = prepare_direct_draft(*args)
    assert {"unsupported_sku", "supplier_snapshot_mismatch", "supplier_not_soyintech",
            "supplier_reference_not_confirmed"} <= codes(result)
    assert result["snapshot"]["lines"][0]["supplier_name"] == "GZTM"


def test_mixed_supplier_order_cannot_export_partial_order():
    args = dossier()
    other_item = {**args[1][0], "id": "other-item"}
    args[1].append(other_item)
    args[3].append({**args[3][0], "order_item_id": "other-item", "supplier_name": "Other supplier"})
    result = prepare_direct_draft(*args)
    assert "supplier_not_soyintech" in codes(result)
    assert result["can_export"] is False


def test_approval_and_snapshot_quantity_are_checked():
    args = dossier()
    args[2].update(status="pending_validation", alibaba_order_id="already-recorded")
    args[3][0]["quantity"] = 1
    assert {"supplier_approval_required", "supplier_order_already_recorded", "supplier_snapshot_mismatch"} <= codes(prepare_direct_draft(*args))


def install_dossier(monkeypatch, args):
    original = server.db.select

    async def select(table, *, params=None):
        if table == "profiles":
            return await original(table, params=params)
        return {"orders": [args[0]], "order_items": args[1], "supplier_orders": [args[2]] if args[2] else [],
                "supplier_order_items": args[3]}[table]

    monkeypatch.setattr(server.db, "select", select)
    mutations = [AsyncMock() for _ in range(4)]
    for name, mock in zip(("insert", "update", "delete", "rpc"), mutations):
        monkeypatch.setattr(server.db, name, mock)
    return mutations


@pytest.mark.parametrize("method,path", [("get", ""), ("post", "/export")])
@pytest.mark.parametrize("token,status", [(None, 401), ("customer-test-token", 403), ("expired-token", 401)])
def test_both_endpoints_require_current_admin_before_exposing_address(client, monkeypatch, method, path, token, status):
    mutations = install_dossier(monkeypatch, dossier())
    response = client.request(method, f"/api/admin/orders/{ADMIN}/soyintech-direct{path}",
        headers={"Authorization": f"Bearer {token}"} if token else {}, json={})
    assert response.status_code == status
    assert "Test Recipient" not in response.text and "Test Street" not in response.text
    for mutation in mutations:
        mutation.assert_not_awaited()


def test_preview_and_confirmed_export_are_read_only(client, monkeypatch):
    args = dossier()
    mutations = install_dossier(monkeypatch, args)
    headers = {"Authorization": "Bearer admin-test-token"}
    path = f"/api/admin/orders/{ADMIN}/soyintech-direct"
    preview = client.get(path, headers=headers)
    assert preview.status_code == 200
    data = preview.json()
    payload = {"expected_updated_at": data["order_updated_at"], "fingerprint": data["fingerprint"], "confirm_manual_export": True}
    exported = client.post(path + "/export", headers=headers, json=payload)
    assert exported.status_code == 200 and exported.json()["exported"] is True
    assert exported.json()["draft"] == data["draft"]
    assert exported.json()["sent"] is False
    for mutation in mutations:
        mutation.assert_not_awaited()


@pytest.mark.parametrize("change", ["address", "quantity", "supplier", "updated_at", "test_order"])
def test_export_reloads_snapshots_and_rejects_stale_preview(client, monkeypatch, change):
    args = dossier()
    install_dossier(monkeypatch, args)
    headers = {"Authorization": "Bearer admin-test-token"}
    path = f"/api/admin/orders/{ADMIN}/soyintech-direct"
    data = client.get(path, headers=headers).json()
    if change == "address": args[0]["shipping_address"]["line1"] = "Changed street"
    if change == "quantity": args[1][0]["quantity"] = 1
    if change == "supplier": args[3][0]["supplier_name"] = "Other supplier"
    if change == "updated_at": args[0]["updated_at"] = "2026-12-04T11:00:00Z"
    if change == "test_order": args[0]["is_test"] = True
    response = client.post(path + "/export", headers=headers, json={"expected_updated_at": data["order_updated_at"],
        "fingerprint": data["fingerprint"], "confirm_manual_export": True})
    assert response.status_code == 409


@pytest.mark.parametrize("override", [{"confirm_manual_export": False}, {"pay": True}])
def test_export_requires_explicit_confirmation_and_forbids_payment_controls(client, monkeypatch, override):
    install_dossier(monkeypatch, dossier())
    preview = prepare_direct_draft(*dossier())
    payload = {"expected_updated_at": preview["order_updated_at"], "fingerprint": preview["fingerprint"],
               "confirm_manual_export": True, **override}
    response = client.post(f"/api/admin/orders/{ADMIN}/soyintech-direct/export",
        headers={"Authorization": "Bearer admin-test-token"}, json=payload)
    assert response.status_code == 422


def test_unknown_order_returns_404_without_creating_a_dossier(client):
    response = client.get(f"/api/admin/orders/{ADMIN}/soyintech-direct",
                          headers={"Authorization": "Bearer admin-test-token"})
    assert response.status_code == 404


def test_blocked_preview_still_visible_but_cannot_export(client, monkeypatch):
    args = dossier()
    args[0]["is_test"] = True
    install_dossier(monkeypatch, args)
    headers = {"Authorization": "Bearer admin-test-token"}
    path = f"/api/admin/orders/{ADMIN}/soyintech-direct"
    preview = client.get(path, headers=headers).json()
    assert "draft" in preview and preview["can_export"] is False
    assert client.post(path + "/export", headers=headers, json={"expected_updated_at": preview["order_updated_at"],
        "fingerprint": preview["fingerprint"], "confirm_manual_export": True}).status_code == 409
