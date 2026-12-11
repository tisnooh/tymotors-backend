"""Pure bounded supplier CSV contract. No database, transport or sale-price writes."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import hashlib
import hmac
import io
import ipaddress
import json
import re
import unicodedata
from urllib.parse import urlsplit

MAX_BYTES = 262144
MAX_ROWS = 20
HEADERS = ("order_reference", "supplier_reference", "quantity", "recipient_name", "address_line1", "address_line2",
           "postal_code", "city", "country", "phone", "order_token", "supplier_status", "product_price",
           "shipping_price", "total_price", "currency", "carrier", "tracking_number", "tracking_url", "dispatch_date")


@dataclass(frozen=True)
class SupplierCsvRow:
    order_reference: str
    supplier_reference: str
    quantity: int
    recipient_name: str
    address_line1: str
    address_line2: str
    postal_code: str
    city: str
    country: str
    phone: str
    order_token: str
    supplier_status: str
    product_price_cents: int | None
    shipping_price_cents: int | None
    total_price_cents: int | None
    currency: str
    carrier: str
    tracking_number: str
    tracking_url: str
    dispatch_date: date | None


def expected_order_token(preview: dict, secret: str | bytes) -> str:
    key = secret.encode() if isinstance(secret, str) else secret
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("A signing secret of at least 32 bytes is required")
    snapshot = preview["snapshot"]
    payload = {key: snapshot.get(key) for key in ("order_id", "order_number", "customer_name", "customer_phone", "shipping_address")}
    payload["lines"] = sorted(({k: line.get(k) for k in ("sku", "quantity", "supplier_reference")}
                               for line in snapshot["lines"]), key=lambda row: json.dumps(row, sort_keys=True))
    return hmac.new(key, json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()


def verify_order_token(token: str, preview: dict, secret: str | bytes) -> bool:
    return isinstance(token, str) and bool(re.fullmatch(r"[a-f0-9]{64}", token)) and hmac.compare_digest(token, expected_order_token(preview, secret))


def verify_returned_row(row: SupplierCsvRow, preview: dict, secret: str | bytes) -> bool:
    """Verify token AND unchanged identity/address against the current owning snapshot."""
    if not verify_order_token(row.order_token, preview, secret):
        return False
    snapshot = preview["snapshot"]
    address = snapshot["shipping_address"]
    expected = (snapshot.get("order_number") or snapshot["order_id"], snapshot["customer_name"],
                address["line1"], address.get("line2") or "", address["postal_code"], address["city"],
                address["country"], snapshot.get("customer_phone") or "")
    actual = (row.order_reference, row.recipient_name, row.address_line1, row.address_line2,
              row.postal_code, row.city, row.country, row.phone)
    return expected == actual and any(line.get("supplier_reference") == row.supplier_reference
        and line.get("quantity") == row.quantity for line in snapshot["lines"])


def _cell(value: str, *, phone: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 1000 or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value):
        raise ValueError("Invalid CSV cell")
    if phone and re.fullmatch(r"\+?[0-9 ().-]{8,30}", value):
        return value
    if value.lstrip().startswith(("=", "+", "-", "@")):
        raise ValueError("Spreadsheet formulas are forbidden")
    return value


def export_supplier_csv(preview: dict, secret: str | bytes, *, delimiter: str = ";") -> bytes:
    if delimiter not in {";", ","}:
        raise ValueError("Unsupported delimiter")
    snapshot = preview["snapshot"]
    lines = snapshot["lines"]
    if not 1 <= len(lines) <= MAX_ROWS:
        raise ValueError("Invalid line count")
    address = snapshot["shipping_address"]
    token = expected_order_token(preview, secret)
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=delimiter, lineterminator="\r\n")
    writer.writerow(HEADERS)
    for line in lines:
        phone = _cell(str(snapshot.get("customer_phone") or ""), phone=True)
        # A leading apostrophe forces a telephone number into a spreadsheet text cell.
        phone = "'" + phone if phone.startswith("+") else phone
        values = [snapshot.get("order_number") or snapshot["order_id"], line["supplier_reference"], str(line["quantity"]),
                  snapshot["customer_name"], address["line1"], address.get("line2") or "", address["postal_code"],
                  address["city"], address["country"], phone, token] + [""] * 9
        writer.writerow([_cell(str(v)) for v in values])
    result = output.getvalue().encode("utf-8-sig")
    if len(result) > MAX_BYTES:
        raise ValueError("CSV too large")
    return result


def _money(value: str) -> int | None:
    if not value:
        return None
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?", value):
        raise ValueError("Prices must be plain nonnegative decimals with at most two places")
    return int(Decimal(value) * 100)


def _tracking_url(value: str) -> str:
    if not value:
        return value
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or not host or parsed.username or parsed.password
                or parsed.port not in (None, 443) or "." not in host or host.endswith((".local", ".internal", ".localhost"))):
            raise ValueError("Invalid tracking URL")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError("Internal tracking URL forbidden")
        if address is None and re.fullmatch(r"[0-9.]+", host):
            raise ValueError("Ambiguous numeric tracking host forbidden")
    except (ValueError, UnicodeError):
        raise ValueError("Tracking URL must be a public HTTPS URL") from None
    return value


def parse_supplier_csv(data: bytes) -> tuple[SupplierCsvRow, ...]:
    if not isinstance(data, bytes) or not data or len(data) > MAX_BYTES:
        raise ValueError("Invalid CSV size")
    try:
        text = data.decode("utf-8-sig", errors="strict")
        first = text.splitlines()[0]
        delimiter = ";" if first.count(";") == len(HEADERS) - 1 else ","
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        header = next(reader)
        if tuple(header) != HEADERS:
            raise ValueError("CSV headers must match the supplier contract exactly")
        rows, seen = [], set()
        order_reference = order_token = None
        for values in reader:
            if len(values) != len(HEADERS) or len(rows) >= MAX_ROWS:
                raise ValueError("Invalid CSV dimensions")
            row = dict(zip(HEADERS, values))
            if row["phone"].startswith("'+"):
                row["phone"] = row["phone"][1:]
            for key, value in row.items():
                _cell(value, phone=key == "phone")
            if (not row["order_reference"] or not row["supplier_reference"]
                    or not all(row[k] for k in ("recipient_name", "address_line1", "postal_code", "city", "phone"))
                    or not re.fullmatch(r"[A-Z]{2}", row["country"])
                    or not re.fullmatch(r"[1-9][0-9]?", row["quantity"]) or not 1 <= int(row["quantity"]) <= 20
                    or not re.fullmatch(r"[a-f0-9]{64}", row["order_token"])):
                raise ValueError("Invalid order identity")
            if row["supplier_reference"] in seen:
                raise ValueError("Duplicate supplier line")
            seen.add(row["supplier_reference"])
            if order_reference is not None and (row["order_reference"] != order_reference or row["order_token"] != order_token):
                raise ValueError("Conflicting order rows")
            order_reference, order_token = row["order_reference"], row["order_token"]
            if row["supplier_status"] not in {"accepted", "unavailable", "shipped"}:
                raise ValueError("Invalid supplier status")
            prices = [_money(row[k]) for k in ("product_price", "shipping_price", "total_price")]
            if any(p is not None for p in prices):
                if any(p is None for p in prices) or row["currency"] not in {"EUR", "USD"} or prices[0] + prices[1] != prices[2]:
                    raise ValueError("Incomplete or inconsistent quote")
            elif row["currency"] not in {"", "EUR", "USD"}:
                raise ValueError("Unsupported currency")
            shipped = row["supplier_status"] == "shipped"
            if shipped and not all(row[k] for k in ("carrier", "tracking_number", "dispatch_date")):
                raise ValueError("Shipment requires carrier, tracking number and ISO dispatch date")
            if not shipped and any(row[k] for k in ("carrier", "tracking_number", "tracking_url", "dispatch_date")):
                raise ValueError("Tracking conflicts with supplier status")
            dispatched = None
            if row["dispatch_date"]:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["dispatch_date"]):
                    raise ValueError("Invalid dispatch date")
                dispatched = date.fromisoformat(row["dispatch_date"])
            identity = {k: row[k] for k in HEADERS[:11]}
            identity["quantity"] = int(row["quantity"])
            rows.append(SupplierCsvRow(**identity, supplier_status=row["supplier_status"],
                product_price_cents=prices[0], shipping_price_cents=prices[1], total_price_cents=prices[2], currency=row["currency"],
                carrier=row["carrier"], tracking_number=row["tracking_number"], tracking_url=_tracking_url(row["tracking_url"]), dispatch_date=dispatched))
        if not rows:
            raise ValueError("Empty supplier CSV")
        return tuple(rows)
    except (UnicodeError, csv.Error, StopIteration, IndexError) as error:
        raise ValueError("Malformed supplier CSV") from error
