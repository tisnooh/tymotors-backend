"""Back-office API. All routes share the live server-side administrator check."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID
import re

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, HttpUrl, field_validator, model_validator

from .cj_api import probe_cj_connections, resolve_cj_variants
from .cj_fulfillment import prepare_cj_dossier
from .cj_dispatch import load_draft_preview, submit_draft, refresh_draft, submission_view
from .soyintech_direct import prepare_direct_draft
from .services.email_service import EmailService
from .services.soyintech_notifications import SoyintechNotifications
from .config import get_settings


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DirectSupplierRecordInput(StrictInput):
    order_updated_at: AwareDatetime
    supplier_updated_at: AwareDatetime
    supplier_order_reference: str = Field(min_length=1, max_length=120)
    payment_reference: str = Field(min_length=1, max_length=120)
    amount_cents: int = Field(gt=0, le=100000000)
    currency: Literal["EUR", "USD"]
    confirm_external_payment: Literal[True]


class StockInput(StrictInput):
    expected_stock: int = Field(ge=0)
    delta: int = Field(ge=-100000, le=100000)
    reason: str = Field(min_length=3, max_length=200)


class ReturnInput(StrictInput):
    order_item_id: UUID
    quantity: int = Field(ge=1, le=20)
    reason: str = Field(min_length=3, max_length=1000)


class ReturnUpdate(StrictInput):
    status: Literal["requested", "review", "accepted", "received", "refunded", "rejected"] | None = None
    restock: bool = False
    notes: str | None = Field(default=None, max_length=2000)


class ChannelInput(StrictInput):
    status: Literal["unpublished", "draft", "to_publish", "published", "needs_update", "error"]
    listing_id: str | None = Field(default=None, max_length=200)
    listing_url: str | None = Field(default=None, max_length=1000, pattern=r"^https://")
    notes: str | None = Field(default=None, max_length=2000)


class SettingsInput(StrictInput):
    shop_name: str = Field(min_length=2, max_length=100)
    contact_email: EmailStr | None = None
    low_stock_threshold: int = Field(ge=0, le=100000)
    currency: Literal["EUR"] = "EUR"


class SupplierLinksRefreshInput(StrictInput):
    expected_updated_at: AwareDatetime


class CjDraftInput(StrictInput):
    expected_updated_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirm_create_unpaid_draft: Literal[True]


class DirectSupplierExportInput(StrictInput):
    expected_updated_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirm_manual_export: Literal[True]


class SupplierNotificationRetryInput(StrictInput):
    expected_log_updated_at: AwareDatetime
    confirm_retry: Literal[True]


class SupplierInput(StrictInput):
    name: str = Field(min_length=2, max_length=160)
    url: HttpUrl | None = None
    notes: str = Field(default="", max_length=5000)
    product_ids: list[UUID] = Field(default_factory=list, max_length=100)
    expected_updated_at: AwareDatetime | None = None

    @field_validator("url")
    @classmethod
    def secure_url(cls, value):
        if value and (value.scheme != "https" or len(str(value)) > 1000 or value.username or value.password):
            raise ValueError("Use a public HTTPS supplier link without credentials")
        return value


class SupplierOrderInput(StrictInput):
    expected_updated_at: AwareDatetime
    status: Literal[
        "pending_validation", "approved", "ordered", "received_by_agent",
        "quality_control", "ready_to_ship", "requires_attention", "cancelled",
    ]
    alibaba_order_id: str | None = Field(default=None, max_length=200)
    agent_order_id: str | None = Field(default=None, max_length=200)
    agent_provider: str = Field(default="CJdropshipping", min_length=2, max_length=100)
    agent_connection_status: Literal["not_connected", "onboarding", "connected"] = "not_connected"
    notes: str | None = Field(default=None, max_length=2000)


class PromotionInput(StrictInput):
    code: str = Field(pattern=r"^[A-Z0-9_-]{3,40}$")
    active: bool = False
    discount_type: Literal["percent", "fixed"]
    value: int = Field(gt=0, le=10000000)
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    minimum_amount_cents: int = Field(default=0, ge=0)
    max_uses: int | None = Field(default=None, gt=0)
    product_ids: list[UUID] = Field(default_factory=list, max_length=100)
    category_ids: list[UUID] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def validate_dates(self):
        if self.discount_type == "percent" and self.value > 100:
            raise ValueError("Percentage must not exceed 100")
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("End date must follow start date")
        return self


def search_filter(q: str, fields: list[str]) -> str:
    # PostgREST filter grammar is not SQL; remove its operators and wildcards.
    term = re.sub(r"[^\w\s@+\-]", " ", q, flags=re.UNICODE).strip()
    return "(" + ",".join(f"{field}.ilike.*{term}*" for field in fields) + ")"


def product_input_data(product: dict, schema) -> dict:
    result = {k: v for k, v in product.items() if k in schema.model_fields}
    result["compatibilities"] = [{k: v for k, v in c.items() if k != "id"} for c in result.get("compatibilities", [])]
    return result


def create_admin_router(db, catalog, require_admin, audit, stripe_test_mode: bool = False):
    router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])

    @router.get("/orders/{order_id}/soyintech-notification")
    async def soyintech_notification_status(order_id: UUID):
        cfg = get_settings()
        return await SoyintechNotifications(cfg, db, EmailService(cfg, db)).status(str(order_id))

    @router.post("/orders/{order_id}/soyintech-notification/retry", status_code=202)
    async def soyintech_notification_retry(order_id: UUID, payload: SupplierNotificationRetryInput, admin=Depends(require_admin)):
        cfg = get_settings()
        result = await SoyintechNotifications(cfg, db, EmailService(cfg, db)).retry(str(order_id), payload.expected_log_updated_at.isoformat())
        await audit(admin, "supplier.notification.retry", str(order_id), {"delivery": result["delivery"]})
        return result

    async def direct_supplier_preview(order_id: UUID):
        orders = await db.select("orders", params={"id": f"eq.{order_id}", "limit": 1,
            "select": "id,order_number,updated_at,status,payment_status,is_test,sales_channel,fulfillment_status,requires_compatibility_review,customer_name,customer_phone,shipping_address"})
        if not orders:
            raise HTTPException(404, "Commande introuvable")
        items = await db.select("order_items", params={"order_id": f"eq.{order_id}", "order": "id.asc", "limit": 21,
            "select": "id,product_id,product_name,sku,quantity,selected_vehicle,compatibility_result"})
        suppliers = await db.select("supplier_orders", params={"order_id": f"eq.{order_id}", "limit": 2,
            "select": "id,status,updated_at,alibaba_order_id,agent_order_id"})
        supplier = suppliers[0] if len(suppliers) == 1 else None
        supplier_items = await db.select("supplier_order_items", params={"supplier_order_id": f"eq.{supplier['id']}", "limit": 21,
            "select": "order_item_id,supplier_order_id,product_id,sku,quantity,supplier_name,supplier_reference"}) if supplier else []
        return prepare_direct_draft(orders[0], items, supplier, supplier_items)

    @router.get("/orders/{order_id}/soyintech-direct")
    async def soyintech_direct_preview(order_id: UUID):
        return await direct_supplier_preview(order_id)

    @router.post("/orders/{order_id}/soyintech-direct/export")
    async def soyintech_direct_export(order_id: UUID, payload: DirectSupplierExportInput):
        preview = await direct_supplier_preview(order_id)
        from datetime import datetime
        try:
            unchanged = datetime.fromisoformat(str(preview["order_updated_at"]).replace("Z", "+00:00")) == payload.expected_updated_at
        except ValueError:
            unchanged = False
        if not unchanged or preview["fingerprint"] != payload.fingerprint:
            raise HTTPException(409, "Le dossier a changé. Rechargez le brouillon avant de l’exporter.")
        if not preview["can_export"]:
            raise HTTPException(409, "Le dossier contient des blocages à résoudre avant export.")
        return {**preview, "exported": True}

    @router.get("/integrations/cj/status")
    async def cj_status():
        cfg = get_settings()
        return await probe_cj_connections(cfg.cj_api_key, shop_id=cfg.cj_shop_id or None)

    @router.get("/products/{product_id}/cj-connection")
    async def cj_product_connection(product_id: UUID):
        products = await db.select("products", params={"id": f"eq.{product_id}", "select": "id,sku", "limit": 1})
        if not products:
            raise HTTPException(404, "Produit introuvable")
        cfg = get_settings()
        result = await resolve_cj_variants(cfg.cj_api_key, [str(product_id)], shop_id=cfg.cj_shop_id)
        connection = (result.get("products", {}).get(str(product_id)) or {}).get("connection") or {}
        return {**result, "expected_platform_product_id": str(product_id),
                "expected_platform_variant_id": products[0]["sku"],
                "sku_matches": bool(connection and connection.get("platformVariantId") == products[0]["sku"]),
                "commercially_verified": False}

    @router.get("/orders/{order_id}/cj-readiness")
    async def cj_order_readiness(order_id: UUID):
        orders = await db.select("orders", params={"id": f"eq.{order_id}", "limit": 1})
        if not orders:
            raise HTTPException(404, "Commande introuvable")
        items = await db.select("order_items", params={"order_id": f"eq.{order_id}", "order": "id.asc", "limit": 21})
        suppliers = await db.select("supplier_orders", params={"order_id": f"eq.{order_id}", "limit": 1})
        supplier = suppliers[0] if suppliers else None
        supplier_items = await db.select("supplier_order_items", params={"supplier_order_id": f"eq.{supplier['id']}", "limit": 21}) if supplier else []
        cfg = get_settings()
        # A diagnostic/free internal order must never reach provider mapping or
        # order APIs. The paid-order/webhook and supplier workflow stay intact.
        excluded = orders[0].get("is_test") is not False or orders[0].get("sales_channel") == "diagnostic"
        cj = {"status": "test_order_excluded", "products": {}} if excluded else await resolve_cj_variants(
            cfg.cj_api_key, list(dict.fromkeys(str(i["product_id"]) for i in items if i.get("product_id"))), shop_id=cfg.cj_shop_id)
        return prepare_cj_dossier(orders[0], items, supplier, supplier_items, cj)

    @router.get("/orders/{order_id}/cj-draft")
    async def cj_draft_preview(order_id: UUID):
        existing = await db.select("cj_order_submissions", params={"order_id": f"eq.{order_id}", "limit": 1})
        if existing:
            return {"scope": "unpaid_cj_draft", "can_submit_draft": False, "can_pay_supplier": False,
                    "submission": submission_view(existing[0]), "blockers": [], "warnings": []}
        _, preview = await load_draft_preview(db, get_settings(), str(order_id))
        return preview

    @router.post("/orders/{order_id}/cj-draft")
    async def cj_draft_submit(order_id: UUID, payload: CjDraftInput, admin=Depends(require_admin)):
        return await submit_draft(db, get_settings(), admin["id"], str(order_id),
                                  payload.expected_updated_at.isoformat(), payload.fingerprint)

    @router.post("/orders/{order_id}/cj-sync")
    async def cj_draft_sync(order_id: UUID, payload: StrictInput, admin=Depends(require_admin)):
        return await refresh_draft(db, get_settings(), admin["id"], str(order_id))

    @router.get("/suppliers")
    async def suppliers(page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)):
        result = await db.page("suppliers", params={"select": "*", "order": "name.asc,id.asc"}, page=page, limit=limit)
        ids = [s["id"] for s in result["items"]]
        links = await db.select("supplier_products", params={"supplier_id": "in.(" + ",".join(ids) + ")"}) if ids else []
        for supplier in result["items"]:
            supplier["product_ids"] = [r["product_id"] for r in links if r["supplier_id"] == supplier["id"]]
        return result

    @router.get("/supplier-product-options")
    async def supplier_product_options():
        return await db.select("products", params={"select": "id,name,sku,slug", "order": "name.asc", "limit": 1000})

    @router.post("/suppliers", status_code=201)
    async def create_supplier(payload: SupplierInput, admin=Depends(require_admin)):
        return await db.rpc("admin_save_supplier", {"p_actor": admin["id"], "p_id": None,
            "p_data": payload.model_dump(mode="json", exclude={"expected_updated_at"}), "p_expected": None})

    @router.put("/suppliers/{supplier_id}")
    async def edit_supplier(supplier_id: UUID, payload: SupplierInput, admin=Depends(require_admin)):
        if not payload.expected_updated_at:
            raise HTTPException(422, "Expected update timestamp required")
        return await db.rpc("admin_save_supplier", {"p_actor": admin["id"], "p_id": str(supplier_id),
            "p_data": payload.model_dump(mode="json", exclude={"expected_updated_at"}), "p_expected": payload.expected_updated_at.isoformat()})

    @router.get("/dashboard")
    async def dashboard(admin=Depends(require_admin)):
        return await db.rpc("admin_dashboard", {"p_actor": admin["id"]})

    @router.get("/catalog-options")
    async def options():
        return {"brands": await catalog.brands(include_inactive=True),
                "categories": await catalog.categories(include_inactive=True)}

    @router.get("/products/{product_id}")
    async def product_detail(product_id: UUID):
        p = await catalog.product_by("id", str(product_id), public_only=False, include_admin=True)
        if not p:
            raise HTTPException(404, "Produit introuvable")
        return p

    @router.get("/orders/{order_id}")
    async def order_detail(order_id: UUID):
        rows = await db.select("orders", params={"id": f"eq.{order_id}", "limit": 1})
        if not rows:
            raise HTTPException(404, "Commande introuvable")
        payment_intent = rows[0].get("stripe_payment_intent_id")
        stripe_prefix = "https://dashboard.stripe.com/test/payments/" if stripe_test_mode else "https://dashboard.stripe.com/payments/"
        supplier_rows = await db.select("supplier_orders", params={"order_id": f"eq.{order_id}", "limit": 1})
        supplier_order = supplier_rows[0] if supplier_rows else None
        if supplier_order:
            supplier_order["items"] = await db.select(
                "supplier_order_items",
                params={"supplier_order_id": f"eq.{supplier_order['id']}", "order": "created_at.asc"},
            )
        return {**rows[0],
                "stripe_dashboard_url": stripe_prefix + payment_intent if payment_intent else None,
                "items": await db.select("order_items", params={"order_id": f"eq.{order_id}", "order": "created_at.asc"}),
                "supplier_order": supplier_order,
                "tracking_events": await db.select("order_tracking_events", params={"order_id": f"eq.{order_id}", "order": "occurred_at.asc,id.asc"}),
                "history": await db.select("admin_audit", params={"resource": f"eq.{order_id}", "order": "created_at.desc", "limit": 50}),
                "emails": await db.select("email_logs", params={"order_id": f"eq.{order_id}", "order": "created_at.desc", "limit": 50}),
                "returns": await db.select("returns", params={"order_id": f"eq.{order_id}", "order": "created_at.desc", "limit": 50})}

    @router.put("/orders/{order_id}/supplier")
    async def update_supplier_order(order_id: UUID, payload: SupplierOrderInput, admin=Depends(require_admin)):
        return await db.rpc("admin_update_supplier_order", {
            "p_actor": admin["id"], "p_order_id": str(order_id), "p_status": payload.status,
            "p_alibaba_order_id": payload.alibaba_order_id, "p_agent_order_id": payload.agent_order_id,
            "p_agent_provider": payload.agent_provider, "p_agent_connection_status": payload.agent_connection_status,
            "p_notes": payload.notes, "p_expected": payload.expected_updated_at.isoformat(),
        })

    @router.post("/orders/{order_id}/soyintech-direct/record")
    async def record_direct_supplier_order(order_id: UUID, payload: DirectSupplierRecordInput, admin=Depends(require_admin)):
        # Record an already placed/paid external order. This endpoint neither
        # creates a supplier order externally nor authorizes or issues a debit.
        return await db.rpc("admin_record_soyintech_direct_order", {
            "p_actor": admin["id"], "p_order_id": str(order_id),
            "p_order_version": payload.order_updated_at.isoformat(),
            "p_supplier_version": payload.supplier_updated_at.isoformat(),
            "p_supplier_order_reference": payload.supplier_order_reference,
            "p_payment_reference": payload.payment_reference,
            "p_amount_cents": payload.amount_cents, "p_currency": payload.currency,
            "p_confirm_external_payment": payload.confirm_external_payment,
        })

    @router.post("/orders/{order_id}/supplier/refresh-links")
    async def refresh_supplier_links(order_id: UUID, payload: SupplierLinksRefreshInput, admin=Depends(require_admin)):
        return await db.rpc("admin_refresh_supplier_links", {
            "p_actor": admin["id"], "p_order_id": str(order_id),
            "p_expected": payload.expected_updated_at.isoformat(),
        })

    @router.get("/inventory")
    async def inventory(page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100),
                        q: str = Query("", max_length=120), status: Literal["", "low", "out", "available"] = ""):
        params = {"select": "*", "order": "stock.asc,id.asc", "status": "neq.archived"}
        if q: params["or"] = search_filter(q, ["name", "sku"])
        if status: params["stock_status"] = f"eq.{status}"
        return await db.page("admin_inventory", params=params, page=page, limit=limit)

    @router.post("/inventory/{product_id}")
    async def adjust_stock(product_id: UUID, payload: StockInput, admin=Depends(require_admin)):
        return await db.rpc("admin_adjust_stock", {"p_actor": admin["id"], "p_product_id": str(product_id),
            "p_expected": payload.expected_stock, "p_delta": payload.delta, "p_reason": payload.reason})

    @router.get("/inventory/{product_id}/movements")
    async def movements(product_id: UUID, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)):
        return await db.page("inventory_movements", params={"product_id": f"eq.{product_id}", "order": "created_at.desc,id.desc"}, page=page, limit=limit)

    @router.get("/customers")
    async def customers(page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100), q: str = Query("", max_length=120)):
        params = {"select": "*", "order": "last_order_at.desc.nullslast,email.asc"}
        if q: params["or"] = search_filter(q, ["full_name", "email"])
        return await db.page("admin_customers", params=params, page=page, limit=limit)

    @router.get("/customers/detail")
    async def customer(email: EmailStr, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)):
        rows = await db.select("admin_customers", params={"email": f"eq.{str(email).lower()}", "limit": 1})
        if not rows: raise HTTPException(404, "Client introuvable")
        orders = await db.page("orders", params={"customer_email": f"ilike.{email}", "order": "created_at.desc,id.desc"}, page=page, limit=limit)
        return {**rows[0], "orders": orders}

    @router.get("/returns")
    async def returns(page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100),
                      status: Literal["", "requested", "review", "accepted", "received", "refunded", "rejected"] = ""):
        params = {"select": "*,orders(order_number,customer_email),order_items(product_name)", "order": "created_at.desc,id.desc"}
        if status: params["status"] = f"eq.{status}"
        return await db.page("returns", params=params, page=page, limit=limit)

    @router.post("/returns", status_code=201)
    async def create_return(payload: ReturnInput, admin=Depends(require_admin)):
        return {"id": await db.rpc("admin_return_action", {"p_actor": admin["id"], "p_id": None, "p_data": payload.model_dump(mode="json")})}

    @router.patch("/returns/{return_id}")
    async def update_return(return_id: UUID, payload: ReturnUpdate, admin=Depends(require_admin)):
        return {"id": await db.rpc("admin_return_action", {"p_actor": admin["id"], "p_id": str(return_id), "p_data": payload.model_dump(exclude_none=True)})}

    @router.get("/channels")
    async def channels():
        return {"items": await db.select("sales_channels", params={"order": "slug.desc"})}

    @router.get("/channels/{channel}")
    async def channel_products(channel: str, page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100), q: str = Query("", max_length=120)):
        channels = await db.select("sales_channels", params={"slug": f"eq.{channel}", "limit": 1})
        if not channels: raise HTTPException(404, "Canal inconnu")
        params = {"select": "id,name,sku,status", "order": "name.asc,id.asc"}
        if q: params["or"] = search_filter(q, ["name", "sku"])
        result = await db.page("products", params=params, page=page, limit=limit)
        ids = [p["id"] for p in result["items"]]
        records = await db.select("product_channels", params={"channel_slug": f"eq.{channel}", "product_id": "in.(" + ",".join(ids) + ")"}) if ids else []
        mapping = {r["product_id"]: r for r in records}
        result["items"] = [{**p, "publication": ({"status": "published" if p["status"] == "active" else "unpublished"} if channels[0]["mode"] == "website" else mapping.get(p["id"], {"status": "unpublished"}))} for p in result["items"]]
        return {**result, "channel": channels[0]}

    @router.put("/channels/{channel}/{product_id}")
    async def update_channel(channel: str, product_id: UUID, payload: ChannelInput, admin=Depends(require_admin)):
        rows = await db.select("sales_channels", params={"slug": f"eq.{channel}", "mode": "eq.manual", "limit": 1})
        if not rows: raise HTTPException(422, "La publication du site dépend du statut produit")
        return await db.rpc("admin_save_record", {"p_actor": admin["id"], "p_kind": "channel", "p_id": str(product_id),
            "p_data": {**payload.model_dump(), "channel_slug": channel}})

    @router.get("/settings")
    async def settings():
        return (await db.select("shop_settings", params={"id": "eq.true", "limit": 1}))[0]

    @router.put("/settings")
    async def save_settings(payload: SettingsInput, admin=Depends(require_admin)):
        return await db.rpc("admin_save_record", {"p_actor": admin["id"], "p_kind": "settings", "p_id": None, "p_data": payload.model_dump(mode="json")})

    @router.get("/promotions")
    async def promotions(page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100), q: str = Query("", max_length=120)):
        params = {"select": "*", "order": "created_at.desc,id.desc"}
        if q: params["or"] = search_filter(q, ["code"])
        return await db.page("promotions", params=params, page=page, limit=limit)

    @router.post("/promotions", status_code=201)
    async def new_promotion(payload: PromotionInput, admin=Depends(require_admin)):
        return await db.rpc("admin_save_record", {"p_actor": admin["id"], "p_kind": "promotion", "p_id": None, "p_data": payload.model_dump(mode="json")})

    @router.put("/promotions/{promotion_id}")
    async def update_promotion(promotion_id: UUID, payload: PromotionInput, admin=Depends(require_admin)):
        return await db.rpc("admin_save_record", {"p_actor": admin["id"], "p_kind": "promotion", "p_id": str(promotion_id), "p_data": payload.model_dump(mode="json")})

    @router.get("/audit")
    async def history(page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100)):
        return await db.page("admin_audit", params={"order": "created_at.desc,id.desc"}, page=page, limit=limit)

    return router
