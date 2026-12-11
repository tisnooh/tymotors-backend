# Supplier automation — 11 December 2026

## Verified supplier replies and actions

- Soyintech accepted direct mainland-France dropshipping and CSV replies with prices/tracking on 4 December. This covers MR3BF2021 BMW F30 sedan 2013–2018 only; USD 42 DDP is not a quote for electronics.
- Caro requested the actual template on 8 December. Sent the blank UTF-8 semicolon CSV on 11 December, Gmail message `1a2636f845d44cd2`, SENT verified with the 247-byte CSV attachment. No customer data, purchase or shipment instruction.
- Noeifevo replied on 8 December: no overseas stock for the proposed CarPlay kit, dispatch from China and indicative delivery 7–10 days. Exact delivered price, model, stock, dropshipping/order interface and remedies remain unconfirmed. Follow-up sent 11 December, Gmail message `1a263701311f3937`.
- Dashcams and useful electronics remain the launch priority. The Soyintech mirror-cap pilot does not validate or connect those products.

## Implemented code

Paid-order notification can attach a signed CSV when explicitly enabled. The importer validates the returned original fields, token, exact pilot mapping, real paid order and sent-export evidence. Quotes are stored without repricing. Shipment imports require an already approved/externally placed and paid supplier order, then atomically store tracking and its event. Private ledgers, row locks, immutable evidence and a durable mailbox cursor protect retries.

IMAP uses TLS and read-only mailbox access. Successful imports invoke the existing customer shipment email with idempotence; an unproven delivery keeps the cursor for recovery. Ambiguous provider delivery is not blindly resent. Admin retry remains necessary if provider acceptance cannot be determined.

`POST /api/admin/orders/{id}/soyintech-direct/record` records evidence of an already completed external purchase/payment; it does not place or pay an order. `POST /api/admin/suppliers/soyintech/poll` is admin-only. `POST /api/jobs/soyintech-csv` requires a separate >=32-byte Bearer secret and supports an external scheduler. Background polling runs every five minutes only when enabled.

## Activation requirements — not yet a live end-to-end integration

1. Caro must accept/return the exact template; current reply asks to see it, not confirmation of the proposed columns.
2. Store the real Zimbra IMAP host, username and password securely in Render, plus dedicated CSV signing and scheduler secrets. Never put them in the frontend or documentation. No browser session is available in this chat to configure Render/OVH.
3. Configure and verify a durable scheduler. Background tasks alone cannot guarantee polling while a free Render service sleeps. No paid scheduler/subscription has been purchased.
4. Agree how supplier orders are actually accepted and paid, accounting for Stripe payout availability. No supplier debit or external order placement is automated by this change.
5. Run an agreed non-purchasing round-trip test through the actual mailbox and provider. Local fixtures are not a real supplier shipment.

Flags default off. Sales remain closed; no stock, sample, real charge or supplier payment performed. Existing prices, historical orders and frontend design are unchanged.

## Verification

- Python: 725 passed, 1 skipped; Starlette/httpx deprecation warning only.
- PostgreSQL PGlite: actual admin approval, matching accepted quote, external-evidence record, transactional shipment, replay, conflict, refund and access guards passed.
- 11 December live checks before release: backend `/api/health` 200; official storefront 200.
- Deployment/remote migration evidence must be recorded separately after execution; tests alone do not prove live activation.
