import base64
from copy import deepcopy
from dataclasses import replace
import csv
import io
from types import SimpleNamespace

import pytest

from app.services.email_templates import EmailAttachment, EmailContent
from app.services.email_service import EmailService
from app.services.soyintech_csv import HEADERS, MAX_BYTES, MAX_ROWS, export_supplier_csv, parse_supplier_csv, verify_order_token, verify_returned_row
from app.soyintech_direct import prepare_direct_draft
from tests.test_soyintech_direct import dossier
from tests.test_email_system import settings, FakeDb

SECRET = 'synthetic-signing-secret-not-a-credential'


def preview():
    args = dossier()
    args[0]['customer_name'] = 'Émilie Martin'
    args[0]['shipping_address']['line1'] = '12 rue "Été"; bâtiment A, entrée B'
    return prepare_direct_draft(*args)


def returned(**changes):
    source = export_supplier_csv(preview(), SECRET)
    rows = list(csv.reader(io.StringIO(source.decode('utf-8-sig')), delimiter=';'))
    row = dict(zip(HEADERS, rows[1]))
    row.update(supplier_status='accepted', product_price='16.00', shipping_price='26.00', total_price='42.00', currency='USD')
    row.update(changes)
    out = io.StringIO(newline='')
    writer = csv.writer(out, delimiter=';')
    writer.writerow(HEADERS)
    writer.writerow([row[k] for k in HEADERS])
    return out.getvalue().encode('utf-8-sig')


def test_french_roundtrip_exact_money_phone_and_hmac():
    row, = parse_supplier_csv(returned())
    assert row.recipient_name == 'Émilie Martin'
    assert row.address_line1 == '12 rue "Été"; bâtiment A, entrée B'
    assert row.quantity == 2 and row.phone.startswith('+33')
    assert (row.product_price_cents, row.shipping_price_cents, row.total_price_cents, row.currency) == (1600, 2600, 4200, 'USD')
    assert verify_order_token(row.order_token, preview(), SECRET)
    assert verify_returned_row(row, preview(), SECRET)
    assert not verify_returned_row(replace(row,quantity=3), preview(), SECRET)
    assert not verify_returned_row(replace(row,address_line1='Changed street'), preview(), SECRET)
    assert export_supplier_csv(preview(), SECRET).startswith(b'\xef\xbb\xbf')
    assert b"'+33" in export_supplier_csv(preview(), SECRET)


@pytest.mark.parametrize('change', ['address','quantity','reference','sku','order_id','order_number'])
def test_signed_order_identity_cannot_be_reused_after_tampering(change):
    row, = parse_supplier_csv(returned())
    changed = deepcopy(preview())
    s = changed['snapshot']
    if change == 'address': s['shipping_address']['line1'] = 'Other street'
    elif change in {'order_id','order_number'}: s[change] = 'other'
    else: s['lines'][0][{'reference':'supplier_reference'}.get(change,change)] = 3 if change == 'quantity' else 'other'
    assert not verify_order_token(row.order_token, changed, SECRET)


@pytest.mark.parametrize('changes', [
    {'order_reference':'=HYPERLINK("bad")'}, {'tracking_number':'@evil'}, {'carrier':'bad\nline'},
    {'supplier_status':'paid'}, {'product_price':'1e2'}, {'product_price':'16,00'}, {'total_price':'42.001'},
    {'total_price':'43.00'}, {'currency':'GBP'}, {'shipping_price':'-1'}, {'quantity':'0'},
    {'supplier_status':'shipped'}, {'tracking_number':'x'},
    {'supplier_status':'shipped','carrier':'Carrier','tracking_number':'ABC','dispatch_date':'2026-02-30'},
    {'supplier_status':'shipped','carrier':'Carrier','tracking_number':'ABC','dispatch_date':'2026-12-06','tracking_url':'https://127.0.0.1/x'},
    {'supplier_status':'shipped','carrier':'Carrier','tracking_number':'ABC','dispatch_date':'2026-12-06','tracking_url':'https://user:pass@example.com/x'},
])
def test_unsafe_inconsistent_supplier_responses_are_rejected(changes):
    with pytest.raises(ValueError): parse_supplier_csv(returned(**changes))


def test_valid_shipment_and_comma_separator():
    data = returned(supplier_status='shipped', carrier='La Poste', tracking_number='ABC123', dispatch_date='2026-12-06', tracking_url='https://laposte.fr/suivi?id=ABC123')
    cells = list(csv.reader(io.StringIO(data.decode('utf-8-sig')),delimiter=';'))
    out = io.StringIO(newline='')
    csv.writer(out,delimiter=',').writerows(cells)
    row, = parse_supplier_csv(out.getvalue().encode())
    assert row.dispatch_date.isoformat() == '2026-12-06' and row.tracking_number == 'ABC123'


def test_bad_headers_duplicates_malformed_and_bounds():
    data = returned()
    header, row = data.decode('utf-8-sig').splitlines()
    cases = [b'', b'x'*(MAX_BYTES+1), b'\xff', (header.replace('currency','carrier')+'\n'+row).encode(),
             (header+'\n'+row+'\n'+row).encode(), (header+'\n'+row+';extra').encode(),
             (header+'\n"unterminated').encode(), (header+'\n'+(row+'\n')*(MAX_ROWS+1)).encode()]
    for bad in cases:
        with pytest.raises(ValueError): parse_supplier_csv(bad)


def test_export_rejects_formula_fields_and_short_secret():
    changed = preview()
    changed['snapshot']['customer_name'] = ' =EVIL()'
    with pytest.raises(ValueError): export_supplier_csv(changed, SECRET)
    with pytest.raises(ValueError): export_supplier_csv(preview(), 'short')


def test_brevo_attachment_bytes_are_base64_and_no_attachment_remains_compatible(monkeypatch):
    captured = {}
    def post(*args, **kwargs):
        captured.update(kwargs['json'])
        return SimpleNamespace(raise_for_status=lambda: None,json=lambda:{'messageId':'synthetic'})
    monkeypatch.setattr('app.services.email_service.httpx.post',post)
    content = EmailContent('Subject','html','text',(EmailAttachment('order.csv',returned()),))
    EmailService(settings(),FakeDb())._brevo_send('supplier@example.test',content)
    assert base64.b64decode(captured['attachment'][0]['content']) == returned()
    assert captured['attachment'][0]['name'] == 'order.csv'
    assert EmailContent('s','h','t').attachments == ()


def test_smtp_attachment_is_same_bytes(monkeypatch):
    captured = []
    class Smtp:
        def __init__(self,*args,**kwargs): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def ehlo(self): pass
        def starttls(self,**kwargs): pass
        def login(self,*args): pass
        def send_message(self,message): captured.append(message)
    monkeypatch.setattr('app.services.email_service.smtplib.SMTP',Smtp)
    content = EmailContent('s','h','t',(EmailAttachment('order.csv',returned()),))
    EmailService(settings(),FakeDb())._smtp_send('supplier@example.test',content)
    part, = captured[0].iter_attachments()
    assert part.get_payload(decode=True) == returned()
    assert part.get_filename() == 'order.csv'


@pytest.mark.parametrize('name',['../order.csv','bad\nname.csv','C:\\order.csv'])
def test_attachment_names_cannot_escape_or_inject_headers(name):
    with pytest.raises(ValueError): EmailAttachment(name,b'x')
