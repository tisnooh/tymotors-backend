-- Records an administrator's attestation of an ALREADY placed/paid direct order.
-- Does not issue a supplier order, payment request or debit.
create table public.soyintech_direct_order_records (
 id uuid primary key default gen_random_uuid(),
 order_id uuid not null unique references public.orders(id),
 supplier_order_id uuid not null unique references public.supplier_orders(id),
 supplier_order_reference text not null unique check(length(supplier_order_reference) between 1 and 120 and supplier_order_reference !~ '[[:cntrl:]]'),
 payment_reference text not null unique check(length(payment_reference) between 1 and 120 and payment_reference !~ '[[:cntrl:]]'),
 amount_cents integer not null check(amount_cents>0),
 currency text not null check(currency in ('USD','EUR')),
 recorded_by uuid not null references public.profiles(id),
 recorded_at timestamptz not null default now()
);
alter table public.soyintech_direct_order_records enable row level security;
revoke all on public.soyintech_direct_order_records from public,anon,authenticated;
grant select,insert on public.soyintech_direct_order_records to service_role;

create function public.admin_record_soyintech_direct_order(
 p_actor uuid,p_order_id uuid,p_order_version timestamptz,p_supplier_version timestamptz,
 p_supplier_order_reference text,p_payment_reference text,p_amount_cents integer,p_currency text,
 p_confirm_external_payment boolean
) returns jsonb language plpgsql security invoker set search_path='' as $$
declare o public.orders%rowtype; s public.supplier_orders%rowtype; v_id uuid;
begin
 perform private.assert_admin(p_actor);
 if p_confirm_external_payment is distinct from true then raise exception 'Confirm externally completed payment'; end if;
 if p_supplier_order_reference is null or length(trim(p_supplier_order_reference)) not between 1 and 120
    or p_payment_reference is null or length(trim(p_payment_reference)) not between 1 and 120
    or p_supplier_order_reference ~ '[[:cntrl:]]' or p_payment_reference ~ '[[:cntrl:]]'
    or p_amount_cents is null or p_amount_cents<=0 or coalesce(p_currency,'') not in ('USD','EUR') then
  raise exception 'Valid supplier order and payment evidence required';
 end if;
 select * into o from public.orders where id=p_order_id for update;
 if not found then raise exception 'Order not found'; end if;
 select * into s from public.supplier_orders where order_id=p_order_id for update;
 if not found then raise exception 'Supplier order not found'; end if;
 if o.updated_at is distinct from p_order_version or s.updated_at is distinct from p_supplier_version then
  raise exception 'Supplier order changed';
 end if;
 if o.payment_status::text is distinct from 'paid' or o.is_test is distinct from false
    or o.sales_channel is distinct from 'website' or coalesce(o.refunded_amount_cents,0)<>0
    or o.status::text in ('cancelled','refunded','payment_failed','shipped','delivered')
    or o.fulfillment_status::text not in ('unfulfilled','processing')
    or o.requires_compatibility_review is distinct from false
    or coalesce(o.stripe_session_id,'') not like 'cs_live_%'
    or coalesce(o.stripe_payment_intent_id,'') not like 'pi_%'
    or o.shipping_address->>'country' is distinct from 'FR'
    or nullif(trim(o.shipping_address->>'recipient_name'),'') is null
    or s.status is distinct from 'approved' or s.approved_by is null or s.approved_at is null
    or s.alibaba_order_id is not null or s.agent_order_id is not null then
  raise exception 'Direct supplier order is not eligible';
 end if;
 if (select count(*) from public.order_items where order_id=o.id)<>1
    or (select count(*) from public.supplier_order_items where supplier_order_id=s.id)<>1
    or not exists(select 1 from public.supplier_order_items si join public.order_items oi on oi.id=si.order_item_id
      where si.supplier_order_id=s.id and oi.order_id=o.id and si.sku='TY-BMW-F30-F32-MIRROR-CAPS'
      and oi.sku=si.sku and oi.product_id=si.product_id and oi.quantity=si.quantity
      and si.supplier_reference='MR3BF2021' and lower(si.supplier_name) like '%soyintech%'
      and oi.compatibility_result->>'status'='compatible'
      and oi.selected_vehicle->>'brand_slug'='bmw' and oi.selected_vehicle->>'chassis'='F30'
      and lower(oi.selected_vehicle->>'body_type') in ('sedan','saloon','berline')
      and oi.selected_vehicle->>'year' in ('2013','2014','2015','2016','2017','2018')) then
  raise exception 'Direct supplier mapping mismatch';
 end if;
 if not exists(select 1 from public.email_logs where order_id=o.id and email_type='supplier_paid_notification'
    and status='sent' and recipient in ('nicy@soyintech.cn','caro@soyintech.cn')
    and metadata->>'exchange_mode'='csv' and metadata->>'order_token_sha256' ~ '^[a-f0-9]{64}$') then
  raise exception 'Confirmed CSV export required';
 end if;
 if not exists(select 1 from public.soyintech_csv_replies where order_id=o.id and supplier_status='accepted'
    and reply->>'currency'=p_currency and (reply->>'total_price_cents')::integer=p_amount_cents) then
  raise exception 'Accepted supplier quote must match external payment';
 end if;
 insert into public.soyintech_direct_order_records(order_id,supplier_order_id,supplier_order_reference,payment_reference,amount_cents,currency,recorded_by)
 values(o.id,s.id,trim(p_supplier_order_reference),trim(p_payment_reference),p_amount_cents,p_currency,p_actor) returning id into v_id;
 update public.supplier_orders set status='ordered',ordered_at=now() where id=s.id;
 update public.orders set fulfillment_status='processing' where id=o.id;
 insert into public.order_tracking_events(order_id,event_key,title,description,source,metadata)
 values(o.id,'supplier_ordered','Commande transmise au fournisseur','La commande directe a été enregistrée après validation du paiement fournisseur.','admin',jsonb_build_object('direct_order_record_id',v_id));
 insert into public.admin_audit(admin_user_id,action,resource,metadata)
 values(p_actor,'supplier_order.direct_record',o.id::text,jsonb_build_object('record_id',v_id,'supplier_order_id',s.id,'amount_cents',p_amount_cents,'currency',p_currency,'external_payment_attested',true));
 return jsonb_build_object('recorded',true,'record_id',v_id,'supplier_status','ordered','payment_issued',false);
end $$;
revoke all on function public.admin_record_soyintech_direct_order(uuid,uuid,timestamptz,timestamptz,text,text,integer,text,boolean) from public,anon,authenticated;
grant execute on function public.admin_record_soyintech_direct_order(uuid,uuid,timestamptz,timestamptz,text,text,integer,text,boolean) to service_role;
