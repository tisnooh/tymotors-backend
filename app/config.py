from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
import re
from urllib.parse import urlsplit
from pydantic import EmailStr, TypeAdapter

PRODUCTION_SUPABASE_HOST = "dzdcaloewimekvddvdlo.supabase.co"


def _csv(name: str, default: str = "") -> list[str]:
    return [value.strip() for value in os.getenv(name, default).split(",") if value.strip()]


def _email_provider() -> str:
    configured = (os.getenv("EMAIL_PROVIDER") or "").strip().lower()
    # Render's free tier blocks SMTP. A configured Brevo key is therefore the
    # strongest signal that the HTTPS transport must be used, even when a
    # stale EMAIL_PROVIDER=smtp value remains in the service environment.
    if (os.getenv("BREVO_API_KEY") or "").strip():
        return "brevo"
    return configured or "brevo"


@dataclass(frozen=True)
class Settings:
    environment: str
    supabase_url: str
    supabase_publishable_key: str
    supabase_service_role_key: str
    frontend_url: str
    cors_origins: list[str]
    cors_origin_regex: str | None
    stripe_secret_key: str
    stripe_webhook_secret: str
    shipping_rate_cents: int
    free_shipping_threshold_cents: int
    cloudinary_url: str
    cloudinary_cloud_name: str
    cloudinary_api_key: str
    cloudinary_api_secret: str
    email_enabled: bool = False
    email_provider: str = "brevo"
    email_from_address: str = ""
    email_from_name: str = "TYMotors"
    email_reply_to: str = ""
    email_token_secret: str = ""
    brevo_api_key: str = ""
    brevo_api_url: str = "https://api.brevo.com/v3/smtp/email"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    stripe_mode: str = "test"
    stripe_automatic_tax: bool = False
    test_catalog_enabled: bool = True
    public_test_checkout_enabled: bool = False
    shipping_countries: tuple[str, ...] = ("FR",)
    cj_api_key: str = ""
    cj_shop_id: str = ""
    soyintech_paid_notifications_enabled: bool = False
    soyintech_csv_exchange_enabled: bool = False
    soyintech_csv_signing_secret: str = ""
    soyintech_csv_inbox_enabled: bool = False
    soyintech_imap_host: str = ""
    soyintech_imap_username: str = ""
    soyintech_imap_password: str = ""
    soyintech_csv_job_secret: str = ""
    email_outbox_enabled: bool = False
    email_test_mode: bool = True
    email_test_recipients: tuple[str, ...] = ()
    email_jobs_secret: str = ""

    @property
    def stripe_test_mode(self) -> bool:
        return self.stripe_mode == "test"

    @property
    def test_catalog_available(self) -> bool:
        # Never opens drafts in live mode, even if the test flag was left enabled.
        return self.stripe_test_mode and self.test_catalog_enabled and self.public_test_checkout_enabled

    def validate(self) -> None:
        if self.email_jobs_secret and len(self.email_jobs_secret.encode()) < 32:
            raise RuntimeError("Email jobs require a dedicated secret of at least 32 bytes")
        if self.soyintech_csv_job_secret and len(self.soyintech_csv_job_secret.encode()) < 32:
            raise RuntimeError("Supplier job requires a dedicated secret of at least 32 bytes")
        if self.soyintech_csv_exchange_enabled:
            if not self.soyintech_paid_notifications_enabled or len(self.soyintech_csv_signing_secret.encode()) < 32:
                raise RuntimeError("Supplier CSV exchange requires notifications and a dedicated signing secret")
            if self.environment != "production" or self.stripe_test_mode:
                raise RuntimeError("Supplier CSV exchange requires live production")
        if self.soyintech_csv_inbox_enabled:
            if not self.soyintech_csv_exchange_enabled:
                raise RuntimeError("Supplier inbox requires the CSV exchange")
            if (not self.soyintech_imap_host or not re.fullmatch(r"[A-Za-z0-9.-]+", self.soyintech_imap_host)
                    or self.soyintech_imap_username.casefold() != "contact@tymotors.fr" or not self.soyintech_imap_password):
                raise RuntimeError("Supplier inbox requires the professional mailbox configuration")
        project = urlsplit(self.supabase_url)
        if (project.scheme != 'https' or not re.fullmatch(r'[a-z0-9-]+\.supabase\.co', project.hostname or '')
                or project.username or project.password or project.port not in (None, 443)
                or project.path not in ('', '/') or project.query or project.fragment):
            raise RuntimeError("SUPABASE_URL must be a hosted Supabase project URL")
        if project.hostname == PRODUCTION_SUPABASE_HOST and (
            self.environment != "production" or self.stripe_test_mode
        ):
            raise RuntimeError("The production database cannot be used for test or staging")
        if not self.supabase_publishable_key:
            raise RuntimeError("SUPABASE_PUBLISHABLE_KEY is required")
        if not self.supabase_service_role_key:
            raise RuntimeError("SUPABASE_SECRET_KEY or SUPABASE_SERVICE_ROLE_KEY is required")
        if self.supabase_publishable_key == self.supabase_service_role_key:
            raise RuntimeError("Publishable and service-role keys must be different")
        if "*" in self.cors_origins:
            raise RuntimeError("CORS_ORIGINS must not contain a wildcard")
        for origin in [self.frontend_url, *self.cors_origins]:
            parsed = urlsplit(origin)
            local = parsed.hostname in {'localhost', '127.0.0.1', '::1'}
            if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in ('', '/') or (parsed.scheme != 'https' and not (local and parsed.scheme == 'http'))):
                raise RuntimeError('SITE_URL and CORS_ORIGINS must be HTTPS origins (HTTP allowed only on loopback)')
        if self.cors_origin_regex:
            if not self.cors_origin_regex.startswith('^https://') or not self.cors_origin_regex.endswith('$'):
                raise RuntimeError('CORS_ORIGIN_REGEX must be an anchored HTTPS expression')
            re.compile(self.cors_origin_regex)
        if self.stripe_mode not in {"test", "live"}:
            raise RuntimeError("STRIPE_MODE must be test or live")
        if self.stripe_secret_key and self.stripe_mode == "test" and not self.stripe_secret_key.startswith(("sk_test_", "rk_test_")):
            raise RuntimeError("A live Stripe key cannot be used in test mode")
        if self.stripe_mode == "live" and (self.environment != "production" or not self.stripe_secret_key.startswith(("sk_live_", "rk_live_"))):
            raise RuntimeError("A live Stripe key cannot be used outside production")
        if self.stripe_automatic_tax:
            raise RuntimeError("STRIPE_AUTOMATIC_TAX must stay disabled until tax totals are stored and reconciled with paid orders")
        if not self.shipping_countries or any(len(code) != 2 or not code.isalpha() or not code.isupper() for code in self.shipping_countries):
            raise RuntimeError("SHIPPING_COUNTRIES must contain ISO two-letter country codes")
        if self.email_enabled:
            if not all((self.email_from_address, self.email_reply_to, self.email_token_secret)):
                raise RuntimeError("Email delivery is enabled but its common configuration is incomplete")
            if len(self.email_token_secret) < 32:
                raise RuntimeError("EMAIL_TOKEN_SECRET must contain at least 32 characters")
            try:
                for address in (self.email_from_address, self.email_reply_to):
                    TypeAdapter(EmailStr).validate_python(address)
                if any(char in self.email_from_name for char in '\r\n'):
                    raise ValueError('Email header contains a newline')
            except ValueError:
                raise RuntimeError('EMAIL_FROM, EMAIL_REPLY_TO and EMAIL_FROM_NAME must be valid email headers') from None
            if self.email_provider == "brevo":
                if not self.brevo_api_key:
                    raise RuntimeError("BREVO_API_KEY is required when EMAIL_PROVIDER=brevo")
                if self.brevo_api_url != "https://api.brevo.com/v3/smtp/email":
                    raise RuntimeError("BREVO_API_URL must use Brevo's HTTPS transactional endpoint")
            elif self.email_provider == "smtp":
                if not all((self.smtp_host, self.smtp_username, self.smtp_password)):
                    raise RuntimeError("SMTP email delivery is enabled but its configuration is incomplete")
                if not 1 <= self.smtp_port <= 65535:
                    raise RuntimeError("SMTP_PORT must be between 1 and 65535")
                if self.smtp_host.casefold() == "smtp.gmail.com" and not self.smtp_use_tls:
                    raise RuntimeError("Gmail SMTP requires TLS")
            else:
                raise RuntimeError("EMAIL_PROVIDER must be either smtp or brevo")


@lru_cache
def get_settings() -> Settings:
    # Legacy Render setting remains compatible; EMAIL_FROM is the canonical setting.
    sender = (os.getenv('EMAIL_FROM') or os.getenv('EMAIL_FROM_ADDRESS') or '').strip()
    environment = os.getenv("ENVIRONMENT", "test").strip().lower()
    stripe_mode = os.getenv("STRIPE_MODE", "test").strip().lower()
    # Authorized rollout: live production notifies eligible supplier snapshots.
    # An explicit false remains the operator kill switch; every other mode is off.
    supplier_notification_default = "true" if environment == "production" and stripe_mode == "live" else "false"
    settings = Settings(
        environment=environment,
        supabase_url=os.getenv("SUPABASE_URL", "").rstrip("/"),
        supabase_publishable_key=os.getenv("SUPABASE_PUBLISHABLE_KEY", ""),
        supabase_service_role_key=(
            os.getenv("SUPABASE_SECRET_KEY", "")
            or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
        ),
        frontend_url=(os.getenv("SITE_URL") or os.getenv("FRONTEND_URL") or "http://localhost:3000").rstrip("/"),
        cors_origins=_csv("CORS_ORIGINS", "http://localhost:3000"),
        cors_origin_regex=os.getenv("CORS_ORIGIN_REGEX") or None,
        stripe_secret_key=os.getenv("STRIPE_SECRET_KEY", ""),
        stripe_webhook_secret=os.getenv("STRIPE_WEBHOOK_SECRET", ""),
        shipping_rate_cents=max(0, int(os.getenv("SHIPPING_RATE_CENTS", "1500"))),
        free_shipping_threshold_cents=max(0, int(os.getenv("FREE_SHIPPING_THRESHOLD_CENTS", "35000"))),
        cloudinary_url=os.getenv("CLOUDINARY_URL", ""),
        cloudinary_cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME", ""),
        cloudinary_api_key=os.getenv("CLOUDINARY_API_KEY", ""),
        cloudinary_api_secret=os.getenv("CLOUDINARY_API_SECRET", ""),
        email_enabled=os.getenv("EMAIL_ENABLED", "false").lower() in {"1", "true", "yes"},
        email_provider=_email_provider(),
        email_from_address=sender,
        email_from_name=os.getenv("EMAIL_FROM_NAME", "TYMotors").strip(),
        email_reply_to=(os.getenv("EMAIL_REPLY_TO") or sender).strip(),
        email_token_secret=os.getenv("EMAIL_TOKEN_SECRET", ""),
        brevo_api_key=os.getenv("BREVO_API_KEY", ""),
        # Pin the provider endpoint so a stale or mistyped environment value
        # cannot redirect credentials or prevent the service from starting.
        brevo_api_url="https://api.brevo.com/v3/smtp/email",
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        smtp_port=int(os.getenv("SMTP_PORT", "587")),
        smtp_username=os.getenv("SMTP_USERNAME", "").strip(),
        smtp_password=os.getenv("SMTP_PASSWORD", ""),
        smtp_use_tls=os.getenv("SMTP_USE_TLS", "true").lower() in {"1", "true", "yes"},
        stripe_mode=stripe_mode,
        stripe_automatic_tax=os.getenv("STRIPE_AUTOMATIC_TAX", "false").lower() in {"1", "true", "yes"},
        test_catalog_enabled=os.getenv("TEST_CATALOG_ENABLED", "true").lower() in {"1", "true", "yes"},
        public_test_checkout_enabled=os.getenv("PUBLIC_TEST_CHECKOUT_ENABLED", "false").lower() in {"1", "true", "yes"},
        shipping_countries=tuple(_csv("SHIPPING_COUNTRIES", "FR")),
        cj_api_key=os.getenv("CJ_API_KEY", "").strip(),
        cj_shop_id=os.getenv("CJ_SHOP_ID", "").strip(),
        soyintech_paid_notifications_enabled=os.getenv("SOYINTECH_PAID_NOTIFICATIONS_ENABLED", supplier_notification_default).strip().lower() in {"1", "true", "yes"},
        soyintech_csv_exchange_enabled=os.getenv("SOYINTECH_CSV_EXCHANGE_ENABLED", "false").strip().lower() in {"1", "true", "yes"},
        soyintech_csv_signing_secret=os.getenv("SOYINTECH_CSV_SIGNING_SECRET", ""),
        soyintech_csv_inbox_enabled=os.getenv("SOYINTECH_CSV_INBOX_ENABLED", "false").strip().lower() in {"1", "true", "yes"},
        soyintech_imap_host=os.getenv("SOYINTECH_IMAP_HOST", "").strip(),
        soyintech_imap_username=os.getenv("SOYINTECH_IMAP_USERNAME", "").strip(),
        soyintech_imap_password=os.getenv("SOYINTECH_IMAP_PASSWORD", ""),
        soyintech_csv_job_secret=os.getenv("SOYINTECH_CSV_JOB_SECRET", ""),
        email_outbox_enabled=os.getenv("EMAIL_OUTBOX_ENABLED", "false").strip().lower() in {"1", "true", "yes"},
        email_test_mode=os.getenv("EMAIL_TEST_MODE", "true").strip().lower() in {"1", "true", "yes"},
        email_test_recipients=tuple(_csv("EMAIL_TEST_RECIPIENTS")),
        email_jobs_secret=os.getenv("EMAIL_JOBS_SECRET", ""),
    )
    return settings
