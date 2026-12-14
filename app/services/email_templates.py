from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import Any
from urllib.parse import urlparse
from app.product_image_policy import permitted_image


@dataclass(frozen=True)
class EmailAttachment:
    name: str
    content: bytes
    content_type: str = "text/csv"

    def __post_init__(self):
        import re
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", self.name)
                or not isinstance(self.content, bytes) or len(self.content) > 262144
                or not re.fullmatch(r"[a-z0-9-]+/[a-z0-9.+-]+", self.content_type)):
            raise ValueError("Invalid attachment")


@dataclass(frozen=True)
class EmailContent:
    subject: str
    html: str
    text: str
    attachments: tuple[EmailAttachment, ...] = ()


def _button(label: str, url: str) -> str:
    return (
        f'<a href="{escape(url, quote=True)}" style="display:block;background:#E10600;'
        'background-image:linear-gradient(#E10600,#E10600);color:#FFFFFF;font:800 12px/1.25 Arial,sans-serif;'
        'letter-spacing:1.35px;text-align:center;text-decoration:none;text-transform:uppercase;'
        f'padding:17px 18px;border:1px solid #FF1A12;border-radius:8px">{escape(label)}&nbsp;&nbsp;→</a>'
    )


def _layout(title: str, body_html: str, body_text: str, *, footer_html: str = "") -> tuple[str, str]:
    html = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="color-scheme" content="dark only"><meta name="supported-color-schemes" content="dark only">
<style>
html,body{{margin:0!important;padding:0!important;width:100%!important;background:#050608!important;color-scheme:dark only!important}}
table,td{{border-collapse:collapse!important}}img{{border:0;display:block}}a{{text-decoration:none}}
.ty-dark{{background-color:#050608!important;background-image:linear-gradient(#050608,#050608)!important}}
.ty-card{{background-color:#0A0B0E!important;background-image:linear-gradient(#0A0B0E,#0A0B0E)!important}}
@media (prefers-color-scheme:dark){{.ty-dark{{background:#050608!important}}.ty-card{{background:#0A0B0E!important}}}}
@media only screen and (max-width:480px){{.ty-shell{{padding:16px 12px!important}}.ty-header{{padding:24px 22px 20px!important}}.ty-main{{padding:30px 22px!important}}.ty-footer{{padding:20px 22px!important}}.ty-title{{font-size:28px!important;line-height:1.12!important}}}}
</style></head>
<body class="body ty-dark" bgcolor="#050608" style="margin:0;background:#050608;background-image:linear-gradient(#050608,#050608);color:#FFFFFF;font-family:Arial,sans-serif;-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#050608" class="ty-dark" style="width:100%;background:#050608;background-image:linear-gradient(#050608,#050608)"><tr><td align="center" class="ty-shell" style="padding:32px 14px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#0A0B0E" class="ty-card" style="width:100%;max-width:620px;background:#0A0B0E;background-image:linear-gradient(#0A0B0E,#0A0B0E);border:1px solid #232B3A;border-top:3px solid #E10600;border-radius:12px">
<tr><td class="ty-header" style="padding:30px 32px 24px;border-bottom:1px solid #151A23">
<div style="color:#FFFFFF;font:800 22px/1 Arial,sans-serif;letter-spacing:5px">TY<span style="color:#E10600;font-size:15px;vertical-align:top">●</span><span style="color:#C7CDD6">MOTORS</span></div>
<div style="margin-top:12px;color:#8E97A6;font:10px/1.4 'Courier New',monospace;letter-spacing:2.4px;text-transform:uppercase">Automotive performance&nbsp;&nbsp;//&nbsp;&nbsp;2026</div>
</td></tr>
<tr><td class="ty-main" style="padding:38px 32px 40px">
<table role="presentation" cellspacing="0" cellpadding="0" style="margin:0 0 20px"><tr><td width="30" style="border-top:1px solid #F2C94C;font-size:1px;line-height:1px">&nbsp;</td><td style="padding-left:12px;color:#F2C94C;font:700 10px/1.2 'Courier New',monospace;letter-spacing:2.4px;text-transform:uppercase">Message TYMotors</td></tr></table>
<h1 class="ty-title" style="margin:0 0 24px;color:#FFFFFF;font:800 34px/1.12 Arial,sans-serif;letter-spacing:-0.8px">{escape(title)}</h1>
<div style="height:1px;background:#232B3A;background-image:linear-gradient(90deg,#E10600 0,#E10600 54px,#232B3A 54px,#232B3A 100%);margin:0 0 26px">&nbsp;</div>
{body_html}
</td></tr>
<tr><td class="ty-footer" style="padding:22px 32px;border-top:1px solid #151A23;color:#8E97A6;font:12px/1.6 Arial,sans-serif">
<strong style="color:#C7CDD6;letter-spacing:0.5px">TYMOTORS</strong>&nbsp;&nbsp;·&nbsp;&nbsp;Pièces et accessoires automobiles.{footer_html}<br><span style="color:#596273">Performance. Style. Technologie.</span>
</td></tr>
</table></td></tr></table></body></html>"""
    return html, f"TYMOTORS\n\n{title}\n\n{body_text}\n\nTYMotors · Pièces et accessoires automobiles."


def welcome(first_name: str | None, account_url: str) -> EmailContent:
    name = escape((first_name or "").strip())
    greeting = f"Bienvenue {name}," if name else "Bienvenue,"
    body = (
        f'<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">{greeting}</p>'
        '<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">Votre compte TYMotors est maintenant actif.</p>'
        '<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">Retrouvez vos commandes, véhicules, favoris et informations personnelles.</p>'
        f'<p style="margin:28px 0 0">{_button("ACCÉDER À MON COMPTE", account_url)}</p>'
    )
    html, text = _layout("Bienvenue chez TYMotors", body, f"{greeting}\nVotre compte TYMotors est maintenant actif.\n\nAccéder à mon compte : {account_url}")
    return EmailContent("Bienvenue chez TYMotors", html, text)


def password_recovery(confirm_url: str) -> EmailContent:
    body = (
        '<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">Vous avez demandé à réinitialiser le mot de passe de votre compte TYMotors.</p>'
        f'<p style="margin:28px 0">{_button("CHOISIR UN NOUVEAU MOT DE PASSE", confirm_url)}</p>'
        '<p style="color:#8e94a3;font:13px/1.6 Arial,sans-serif">Ce lien est temporaire et ne fonctionne qu’une fois. Si vous n’êtes pas à l’origine de cette demande, ignorez cet e-mail.</p>'
    )
    html, text = _layout(
        "Réinitialisez votre mot de passe",
        body,
        f"Choisissez un nouveau mot de passe TYMotors : {confirm_url}\n\nSi vous n’êtes pas à l’origine de cette demande, ignorez cet e-mail.",
    )
    return EmailContent("TYMotors — réinitialisation du mot de passe", html, text)


def newsletter_confirmation(confirm_url: str) -> EmailContent:
    body = (
        '<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">Une dernière étape.</p>'
        '<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">Confirmez votre inscription pour recevoir nos nouveautés, produits, sélections automobiles et offres.</p>'
        f'<p style="margin:28px 0">{_button("CONFIRMER MON INSCRIPTION", confirm_url)}</p>'
        '<p style="color:#8e94a3;font:13px/1.6 Arial,sans-serif">Si vous n’avez pas demandé cette inscription, ignorez cet email.</p>'
    )
    html, text = _layout("Confirmez votre inscription", body, f"Confirmez votre inscription TYMotors : {confirm_url}\n\nSi vous ne l’avez pas demandée, ignorez cet email.")
    return EmailContent("Confirmez votre inscription à TYMotors", html, text)


def account_confirmation(confirm_url: str) -> EmailContent:
    body = ('<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">Confirmez votre adresse email pour finaliser votre compte TYMotors.</p>'
            + _button("CONFIRMER MON COMPTE", confirm_url))
    html, text = _layout("Confirmez votre adresse email", body, "Confirmer mon compte TYMotors : " + confirm_url)
    return EmailContent("TYMotors — confirmez votre compte", html, text)


def _money(cents: int, currency: str) -> str:
    sign = "-" if cents < 0 else ""
    euros, remainder = divmod(abs(cents), 100)
    amount = f"{euros:,}".replace(",", "\u202f")
    if remainder:
        amount += f",{remainder:02d}"
    symbol = "€" if currency.upper() == "EUR" else currency.upper()
    return f"{sign}{amount}\u00a0{symbol}"


def _order_summary(order: dict[str, Any], items: list[dict[str, Any]]) -> tuple[str, str]:
    html_rows, text_rows = [], []
    for item in items:
        name = escape(str(item.get("product_name") or "Produit"))
        quantity = int(item.get("quantity") or 1)
        price = _money(int(item.get("unit_amount_cents") or 0) * quantity, order.get("currency", "EUR"))
        vehicle = item.get("selected_vehicle") or {}
        vehicle_text = " ".join(str(vehicle.get(k) or "") for k in ("brand_slug", "model", "generation", "year")).strip()
        sku = escape(str(item.get("sku") or ""))
        extra = f'<br><span style="color:#8e94a3;font-size:12px">{sku}{" · " if sku and vehicle_text else ""}{escape(vehicle_text)}</span>' if sku or vehicle_text else ""
        image_url = permitted_image(str(item.get("image_url") or "")) or ""
        parsed = urlparse(image_url)
        image = f'<img src="{escape(image_url, quote=True)}" width="58" height="58" alt="" style="display:block;width:58px;height:58px;object-fit:cover;border-radius:5px">' if parsed.scheme == "https" and parsed.hostname else ""
        html_rows.append(f'<tr><td width="68" style="padding:10px 10px 10px 0">{image}</td><td style="padding:10px 0;color:#fff">{name}{extra} × {quantity}</td><td align="right" style="color:#fff">{price}</td></tr>')
        text_rows.append(f"- {item.get('product_name') or 'Produit'} ({item.get('sku') or 'sans variante'}) × {quantity} — {price}" + (f" — {vehicle_text}" if vehicle_text else ""))
    currency = order.get("currency", "EUR")
    totals = [
        ("Sous-total", int(order.get("subtotal_cents") or 0)),
        ("Livraison", int(order.get("shipping_amount_cents") or 0)),
        ("Taxes", int(order.get("tax_amount_cents") or 0)),
        ("Total", int(order.get("total_cents") or 0)),
    ]
    total_rows = "".join(f'<tr><td colspan="2" style="padding-top:8px;color:{"#f2c94c" if label == "Total" else "#aeb3bf"};font-weight:{"bold" if label == "Total" else "normal"}">{label}</td><td align="right" style="padding-top:8px;color:{"#f2c94c" if label == "Total" else "#fff"};font-weight:{"bold" if label == "Total" else "normal"}">{_money(cents, currency)}</td></tr>' for label, cents in totals)
    table = '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:20px 0;border-top:1px solid #303541">' + "".join(html_rows) + total_rows + '</table>'
    return table, "\n".join(text_rows) + "\n" + "\n".join(f"{label} : {_money(cents, currency)}" for label, cents in totals)


def order_event(kind: str, order: dict[str, Any], items: list[dict[str, Any]], order_url: str, *, amount_cents: int | None = None) -> EmailContent:
    number = str(order.get("order_number") or "")
    titles = {
        "order_confirmation": (f"Commande TYMotors #{number}", "Commande enregistrée"),
        "payment_confirmed": (f"Paiement confirmé — commande #{number}", "Paiement confirmé"),
        "order_processing": ("Votre commande TYMotors est en préparation", "Commande en préparation"),
        "order_shipped": ("Votre commande TYMotors est en route", "Commande expédiée"),
        "order_delivered": ("Votre commande TYMotors a été livrée", "Commande livrée"),
        "order_cancelled": (f"Commande #{number} annulée", "Commande annulée"),
        "refund_confirmed": ("Remboursement TYMotors confirmé", "Remboursement confirmé"),
    }
    subject, title = titles[kind]
    summary_html, summary_text = _order_summary(order, items)
    intro = {
        "order_confirmation": "Merci. Votre commande a bien été enregistrée.",
        "payment_confirmed": "Votre paiement a été confirmé de manière sécurisée.",
        "order_processing": "Notre équipe prépare actuellement votre commande.",
        "order_shipped": "Votre commande a quitté nos locaux.",
        "order_delivered": "Votre commande est indiquée comme livrée.",
        "order_cancelled": "Votre commande a été annulée.",
        "refund_confirmed": "Stripe a confirmé votre remboursement. Son apparition sur votre compte dépend ensuite du délai de votre banque.",
    }[kind]
    details = ""
    details_text = ""
    if kind == "order_shipped":
        carrier = escape(str(order.get("carrier") or "Transporteur"))
        tracking = escape(str(order.get("tracking_number") or ""))
        details = f'<p style="color:#d5d8df">{carrier} · N° {tracking}</p>'
        details_text = f"\n{carrier} · N° {tracking}"
    if kind == "refund_confirmed" and amount_cents is not None:
        amount = _money(amount_cents, order.get("currency", "EUR"))
        details = f'<p style="color:#f2c94c;font-weight:bold">Montant remboursé : {amount}</p>'
        details_text = f"\nMontant remboursé : {amount}"
    if kind == "order_confirmation":
        address = order.get("shipping_address") or {}
        lines = [address.get("line1"), address.get("line2"), " ".join(filter(None, [address.get("postal_code"), address.get("city")])), address.get("country")]
        lines = [escape(str(line)) for line in lines if line]
        if lines:
            details += f'<p style="color:#aeb3bf;font:14px/1.6 Arial,sans-serif"><strong style="color:#fff">Adresse de livraison</strong><br>{"<br>".join(lines)}</p>'
            details_text += "\nAdresse de livraison : " + ", ".join(lines)
    if kind == "order_cancelled" and order.get("payment_status") == "paid":
        details += '<p style="color:#aeb3bf;font:14px/1.6 Arial,sans-serif">Si un paiement a été encaissé, le remboursement est confirmé séparément après validation par Stripe.</p>'
        details_text += "\nTout remboursement éventuel sera confirmé séparément après validation par Stripe."
    action_url = order.get("tracking_url") if kind == "order_shipped" and order.get("tracking_url") else order_url
    action_label = "SUIVRE MA COMMANDE" if kind == "order_shipped" else "VOIR MA COMMANDE"
    body = f'<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">Commande #{escape(number)}</p><p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif">{escape(intro)}</p>{details}{summary_html}<p style="margin:28px 0 0">{_button(action_label, action_url)}</p>'
    html, text = _layout(title, body, f"Commande #{number}\n{intro}{details_text}\n\n{summary_text}\n\n{action_label} : {action_url}")
    return EmailContent(subject, html, text)


def _safe_action_url(value: str) -> str:
    parsed = urlparse(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or any(ord(char) < 32 for char in value)):
        raise ValueError("An HTTPS action URL without credentials is required")
    return value


def _paragraphs(value: str) -> str:
    return "".join('<p style="color:#d5d8df;font:16px/1.7 Arial,sans-serif;white-space:pre-wrap">'
                   + escape(paragraph) + "</p>" for paragraph in value.split("\n\n") if paragraph)


def support_receipt(reference: str, subject: str, support_url: str) -> EmailContent:
    url = _safe_action_url(support_url)
    text = (f"Nous avons bien reçu votre demande {reference}.\nObjet : {subject}\n"
            "Notre équipe vous répondra par email.\n\nRetrouver le service clients : " + url)
    body = _paragraphs(text.split("\n\nRetrouver", 1)[0]) + _button("SERVICE CLIENTS", url)
    html, plain = _layout("Votre demande a bien été reçue", body, text)
    return EmailContent(f"TYMotors — demande {reference} reçue", html, plain)


def support_operator_notification(reference: str, name: str, customer_email: str,
                                  subject: str, message: str, admin_url: str) -> EmailContent:
    url = _safe_action_url(admin_url)
    text = (f"Demande {reference}\nDe : {name} <{customer_email}>\nObjet : {subject}\n\n"
            f"{message}\n\nOuvrir la demande : {url}")
    body = _paragraphs(text.rsplit("\n\nOuvrir", 1)[0]) + _button("OUVRIR LA DEMANDE", url)
    html, plain = _layout("Nouvelle demande au service clients", body, text)
    return EmailContent(f"TYMotors SAV — {reference}", html, plain)


def support_reply(reference: str, subject: str, message: str, support_url: str) -> EmailContent:
    url = _safe_action_url(support_url)
    text = f"Réponse à votre demande {reference}\nObjet : {subject}\n\n{message}\n\nService clients : {url}"
    body = _paragraphs(text.rsplit("\n\nService", 1)[0]) + _button("SERVICE CLIENTS", url)
    html, plain = _layout("Une réponse à votre demande", body, text)
    return EmailContent(f"TYMotors — réponse à votre demande {reference}", html, plain)


def _marketing_footer(unsubscribe_url: str) -> str:
    url = _safe_action_url(unsubscribe_url)
    return ('<br>Vous recevez cet email après confirmation de votre inscription.'
            f'<br><a href="{escape(url, quote=True)}" style="color:#C7CDD6;text-decoration:underline">'
            "Me désinscrire des emails marketing</a>")


def newsletter_message(subject: str, content: str, unsubscribe_url: str,
                       *, preview_text: str = "", is_test: bool = False) -> EmailContent:
    footer = _marketing_footer(unsubscribe_url)
    preview = f'<div style="display:none;max-height:0;overflow:hidden">{escape(preview_text)}</div>' if preview_text else ""
    notice = "[TEST] " if is_test else ""
    html, text = _layout(subject, preview + _paragraphs(content),
                         content + "\n\nMe désinscrire : " + unsubscribe_url, footer_html=footer)
    return EmailContent(notice + subject, html, text)


def abandoned_cart_message(items: list[dict[str, Any]], cart_url: str,
                            unsubscribe_url: str, *, is_test: bool = False) -> EmailContent:
    url = _safe_action_url(cart_url)
    lines = [f"- {item.get('product_name') or 'Article'} × {int(item['quantity'])}" for item in items]
    text = ("Vous avez laissé des articles dans votre panier.\n\n" + "\n".join(lines)
            + "\n\nPrix et disponibilités seront vérifiés lors de votre retour."
            + "\n\nRetrouver mon panier : " + url + "\n\nMe désinscrire : " + unsubscribe_url)
    body = _paragraphs("Vous avez laissé des articles dans votre panier.\n\n" + "\n".join(lines))
    body += '<p style="color:#8e94a3;font:13px/1.6 Arial,sans-serif">Prix et disponibilités seront vérifiés lors de votre retour.</p>'
    body += _button("RETROUVER MON PANIER", url)
    html, plain = _layout("Votre sélection vous attend", body, text,
                          footer_html=_marketing_footer(unsubscribe_url))
    return EmailContent(("[TEST] " if is_test else "") + "TYMotors — votre panier", html, plain)


def invoice_available(invoice_number: str, document_url: str, *,
                      legal_verified: bool = False, issued: bool = False,
                      is_test: bool = False) -> EmailContent:
    """Link an already issued document; never invent an invoice or legal identity."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,79}", invoice_number):
        raise ValueError("A valid issued invoice number is required")
    url = _safe_action_url(document_url)
    if not is_test and not (legal_verified and issued):
        raise ValueError("A legally verified, already issued invoice is required")
    title = "SPECIMEN — document de test" if is_test else "Votre facture est disponible"
    intro = ("Ce document de test est sans valeur fiscale et ne constitue pas une facture."
             if is_test else f"Votre facture n° {invoice_number} est disponible.")
    body = _paragraphs(intro) + _button("CONSULTER LE DOCUMENT", url)
    html, text = _layout(title, body, intro + "\n\nConsulter le document : " + url)
    return EmailContent(("[TEST] SPECIMEN" if is_test else "TYMotors — facture") + f" {invoice_number}", html, text)
