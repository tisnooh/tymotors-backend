from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, ValidationInfo, field_validator, model_validator


def _standard_sale_price(value: float) -> float:
    if not value.is_integer() or int(value) % 10 != 9:
        raise ValueError("Le prix de vente doit être un montant entier en euros se terminant par 9 (ex. 299 €).")
    return value


class ProductCompatibility(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brand_slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    model: str | None = Field(default=None, max_length=100)
    chassis: str | None = Field(default=None, max_length=50)
    generation: str | None = Field(default=None, max_length=100)
    year_from: int | None = Field(default=None, ge=1950, le=2100)
    year_to: int | None = Field(default=None, ge=1950, le=2100)
    body_types: list[str] = Field(default_factory=list)
    facelift: Literal["pre-lci", "lci", "any", "unknown"] = "unknown"
    required_trim: list[str] = Field(default_factory=list)
    excluded_trims: list[str] = Field(default_factory=list)
    camera_compatible: bool | None = None
    parking_sensor_compatible: bool | None = None
    notes: str | None = Field(default=None, max_length=1000)
    is_verified: bool = False

    @model_validator(mode="after")
    def valid_range(self):
        if self.year_from and self.year_to and self.year_from > self.year_to:
            raise ValueError("year_from must be <= year_to")
        return self


class VehicleSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brand_slug: str = Field(min_length=1, max_length=100, pattern=r'^[a-z0-9-]+$')
    model: str | None = Field(default=None, max_length=100)
    chassis: str | None = Field(default=None, max_length=50)
    generation: str | None = Field(default=None, max_length=100)
    year: int | None = Field(default=None, ge=1950, le=2100)
    body_type: str | None = Field(default=None, max_length=100)
    facelift: Literal["pre-lci", "lci", "unknown"] | None = None
    trim: str | None = Field(default=None, max_length=100)
    has_camera: bool | None = None
    has_parking_sensors: bool | None = None


class SupplierData(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    supplier_reference: str | None = Field(default=None, max_length=200)
    supplier_name: str | None = Field(default=None, max_length=200)
    supplier_url: str | None = Field(default=None, max_length=1000)
    exact_source_url: str | None = Field(default=None, max_length=1000)
    cost_price: float | None = Field(default=None, ge=0)
    shipping_cost: float | None = Field(default=None, ge=0)
    landed_cost: float | None = Field(default=None, ge=0)
    margin_amount: float | None = None
    margin_percent: float | None = None
    moq: int | None = Field(default=None, ge=1)
    supplier_verified: bool = False
    notes: str | None = None

    @field_validator("exact_source_url")
    @classmethod
    def valid_exact_source_url(cls, value):
        from urllib.parse import urlparse
        if not value or not value.strip():
            return None
        value = value.strip()
        url = urlparse(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password or any(c.isspace() for c in value):
            raise ValueError("Exact supplier link must be an HTTPS URL")
        return value


class ProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    low_stock_threshold: int | None = Field(default=None, ge=0, le=100000)
    tags: list[str] = Field(default_factory=list, max_length=30)
    slug: str | None = Field(default=None, min_length=3, max_length=120, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=2, max_length=160)
    subtitle: str = Field(default="", max_length=240)
    description: str = Field(min_length=20, max_length=5000)
    price: float = Field(gt=0, le=100000)
    compare_at_price: float | None = Field(default=None, gt=0, le=100000)
    currency: str = Field(default="EUR", pattern=r"^[A-Z]{3}$")
    images: list[str] = Field(default_factory=list)
    category_slug: str
    subcategory: str = ""
    compatible_brands: list[str] = Field(default_factory=list)
    compatibilities: list[ProductCompatibility] = Field(default_factory=list)
    badges: list[str] = Field(default_factory=list)
    sku: str = Field(min_length=2, max_length=80)
    stock: int = Field(default=0, ge=0, le=100000)
    rating: float | None = Field(default=None, ge=0, le=5)
    review_count: int = Field(default=0, ge=0)
    featured: bool = False
    specs: dict[str, Any] = Field(default_factory=dict)
    package_contents: list[str] = Field(default_factory=list)
    installation_difficulty: Literal["easy", "medium", "advanced", "professional"] | None = None
    installation_minutes: int | None = Field(default=None, ge=0, le=1440)
    tools_required: list[str] = Field(default_factory=list)
    warranty_months: int | None = Field(default=None, ge=0, le=120)
    delivery_estimate: str | None = Field(default=None, max_length=200)
    status: Literal["draft", "active", "archived"] = "draft"
    is_verified: bool = False
    admin: SupplierData = Field(default_factory=SupplierData)

    @field_validator("price")
    @classmethod
    def standard_sale_price(cls, value: float, info: ValidationInfo):
        # A partial edit must not reprice a legacy record implicitly.
        if (info.context or {}).get("preserve_existing_price"):
            return value
        return _standard_sale_price(value)

    @model_validator(mode="after")
    def active_is_complete(self):
        from urllib.parse import urlparse
        from app.product_image_policy import image_usage_denied
        if len(self.images) > 20 or any(urlparse(url).scheme != "https" or not urlparse(url).hostname for url in self.images):
            raise ValueError("At most 20 HTTPS image URLs are allowed")
        if any(image_usage_denied(url) for url in self.images):
            raise ValueError("Image use denied by its source: remove the restricted photo before saving")
        if self.compare_at_price is not None and self.compare_at_price <= self.price:
            raise ValueError("compare_at_price must exceed price")
        if self.status != "active":
            return self
        missing: list[str] = []
        if not self.is_verified: missing.append("is_verified")
        if not self.images: missing.append("images")
        if not self.compatibilities or not all(c.is_verified for c in self.compatibilities): missing.append("verified compatibilities")
        if not self.package_contents: missing.append("package_contents")
        if not self.installation_difficulty: missing.append("installation_difficulty")
        if not self.delivery_estimate: missing.append("delivery_estimate")
        if not (self.admin.supplier_name or "").strip() or not self.admin.supplier_verified: missing.append("verified supplier")
        if not self.admin.supplier_reference or not self.admin.supplier_reference.strip(): missing.append("supplier_reference")
        if self.admin.cost_price is None: missing.append("cost_price")
        if self.admin.shipping_cost is None: missing.append("shipping_cost")
        if missing:
            raise ValueError("Active products require: " + ", ".join(missing))
        return self


class ProductUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str | None = Field(default=None, min_length=3, max_length=120, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    expected_updated_at: str | None = None
    low_stock_threshold: int | None = Field(default=None, ge=0, le=100000)
    tags: list[str] | None = Field(default=None, max_length=30)
    name: str | None = Field(default=None, min_length=2, max_length=160)
    subtitle: str | None = Field(default=None, max_length=240)
    description: str | None = Field(default=None, min_length=20, max_length=5000)
    price: float | None = Field(default=None, gt=0, le=100000)
    compare_at_price: float | None = Field(default=None, gt=0, le=100000)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    images: list[str] | None = None
    category_slug: str | None = None
    subcategory: str | None = None
    compatible_brands: list[str] | None = None
    compatibilities: list[ProductCompatibility] | None = None
    badges: list[str] | None = None
    sku: str | None = Field(default=None, min_length=2, max_length=80)
    stock: int | None = Field(default=None, ge=0, le=100000)
    rating: float | None = Field(default=None, ge=0, le=5)
    review_count: int | None = Field(default=None, ge=0)
    featured: bool | None = None
    specs: dict[str, Any] | None = None
    package_contents: list[str] | None = None
    installation_difficulty: Literal["easy", "medium", "advanced", "professional"] | None = None
    installation_minutes: int | None = Field(default=None, ge=0, le=1440)
    tools_required: list[str] | None = None
    warranty_months: int | None = Field(default=None, ge=0, le=120)
    delivery_estimate: str | None = Field(default=None, max_length=200)
    status: Literal["draft", "active", "archived"] | None = None
    is_verified: bool | None = None
    admin: SupplierData | None = None

    @field_validator("price")
    @classmethod
    def standard_sale_price(cls, value: float | None):
        return None if value is None else _standard_sale_price(value)


class CartItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(min_length=1, max_length=100, pattern=r'^[a-zA-Z0-9_-]+$')
    quantity: int = Field(default=1, ge=1, le=20)
    selected_vehicle: VehicleSelection | None = None


class CartUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(min_length=1, max_length=100, pattern=r'^[a-zA-Z0-9_-]+$')
    quantity: int = Field(ge=0, le=20)


class WishlistInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(min_length=1, max_length=100, pattern=r'^[a-zA-Z0-9_-]+$')


class NewsletterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    locale: str = "fr"
    consent_source: Literal["footer", "account", "checkout"] = "footer"
    website: str = Field(default="", max_length=200)


class EmailPreferencesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    newsletter: bool


class WelcomeEmailInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first_name: str | None = Field(default=None, max_length=100)


class AuthEmailInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr


class LoginInput(AuthEmailInput):
    password: str = Field(min_length=1, max_length=128)


class ContactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=100)
    email: EmailStr
    subject: str = Field(min_length=3, max_length=160)
    message: str = Field(min_length=10, max_length=5000)
    website: str = Field(default="", max_length=200)


class AdminOrderUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_updated_at: str
    fulfillment_status: Literal["unfulfilled", "processing", "shipped", "delivered", "cancelled", "requires_review"]
    tracking_number: str | None = Field(default=None, max_length=200)
    carrier: str | None = Field(default=None, max_length=100)
    tracking_url: str | None = Field(default=None, max_length=1000, pattern=r"^https://")

    @field_validator('tracking_url')
    @classmethod
    def safe_tracking_url(cls, value):
        from urllib.parse import urlsplit
        if value:
            parsed = urlsplit(value)
            if not parsed.hostname or parsed.username or parsed.password or any(c.isspace() for c in value):
                raise ValueError('Tracking URL must be HTTPS without credentials or whitespace')
        return value


class OrderTrackingLookupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_number: str = Field(min_length=8, max_length=40, pattern=r"^TY-[A-Z0-9-]+$")
    email: EmailStr

    @field_validator("order_number", mode="before")
    @classmethod
    def normalize_order_number(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class ProfileUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    full_name: str | None = Field(default=None, max_length=160)
    phone: str | None = Field(default=None, max_length=40)
    billing_address: dict[str, Any] | None = None
    shipping_address: dict[str, Any] | None = None


class WithdrawalInput(OrderTrackingLookupInput):
    name: str = Field(min_length=2, max_length=160)
    message: str = Field(default='', max_length=2000)
    confirmed: Literal[True]


class WithdrawalStatusInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['new', 'in_progress', 'closed']
    expected_status: Literal['new', 'in_progress', 'closed']
