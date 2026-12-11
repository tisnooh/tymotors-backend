-- Private immutable reply ledger. No repricing and no supplier payment authority.
create table public.soyintech_csv_replies (
 id uuid primary key default gen_random_uuid(),
 order_id uuid not null references public.orders(id),
 attachment_sha256 text not null check(attachment_sha256 ~ '^[a-f0-9]{64}$'),
 supplier_status text not null check(supplier_status in ('accepted','unavailable','shipped')),
 reply jsonb not null,
 created_at timestamptz not null default now(),
 unique(order_id,attachment_sha256)
);
alter table public.soyintech_csv_replies enable row level security;
revoke all on public.soyintech_csv_replies from public,anon,authenticated;
grant select,insert on public.soyintech_csv_replies to service_role;

create table public.soyintech_csv_mailbox_state (
 id integer primary key check(id=1), uidvalidity bigint not null check(uidvalidity>0),
 last_uid bigint not null check(last_uid>=0), updated_at timestamptz not null default now()
);
alter table public.soyintech_csv_mailbox_state enable row level security;
revoke all on public.soyintech_csv_mailbox_state from public,anon,authenticated;
grant select,insert,update on public.soyintech_csv_mailbox_state to service_role;
create function public.advance_soyintech_mailbox_state(p_uidvalidity bigint,p_last_uid bigint) returns void
 language sql security invoker set search_path=public,pg_temp as $$
 insert into public.soyintech_csv_mailbox_state(id,uidvalidity,last_uid) values(1,p_uidvalidity,p_last_uid)
 on conflict(id) do update set uidvalidity=excluded.uidvalidity,
 last_uid=case when excluded.uidvalidity=soyintech_csv_mailbox_state.uidvalidity then greatest(soyintech_csv_mailbox_state.last_uid,excluded.last_uid) else excluded.last_uid end,
 updated_at=now() where excluded.uidvalidity>=soyintech_csv_mailbox_state.uidvalidity;
$$;
revoke all on function public.advance_soyintech_mailbox_state(bigint,bigint) from public,anon,authenticated;
grant execute on function public.advance_soyintech_mailbox_state(bigint,bigint) to service_role;

create or replace function public.import_soyintech_csv_reply(
 p_order_id uuid, p_order_version timestamptz, p_supplier_version timestamptz,
 p_attachment_sha256 text, p_token_sha256 text, p_quantity integer, p_reply jsonb
) returns jsonb language plpgsql security invoker set search_path=public,pg_temp as $$
declare o public.orders%rowtype; s public.supplier_orders%rowtype; previous public.soyintech_csv_replies%rowtype; v_status text:=p_reply->>'supplier_status'; v_dispatch timestamptz;
begin
 select * into o from public.orders where id=p_order_id for update;
 if not found then raise exception 'Supplier order not found'; end if;
 select * into s from public.supplier_orders where order_id=p_order_id for update;
 if not found then raise exception 'Supplier order not found'; end if;
 if o.is_test is distinct from false or o.payment_status::text is distinct from 'paid' or o.status::text in ('cancelled','refunded','payment_failed')
    or coalesce(o.refunded_amount_cents,0)<>0 or coalesce(o.stripe_session_id,'') not like 'cs_live_%'
    or coalesce(o.stripe_payment_intent_id,'') not like 'pi_%' or o.sales_channel::text is distinct from 'website'
    or s.status='cancelled' or s.alibaba_order_id is not null or s.agent_order_id is not null then
  raise exception 'Supplier order is not eligible';
 end if;
 if (select count(*) from public.order_items where order_id=o.id)<>1
    or (select count(*) from public.supplier_order_items where supplier_order_id=s.id)<>1
    or not exists(select 1 from public.supplier_order_items si join public.order_items oi on oi.id=si.order_item_id
      where si.supplier_order_id=s.id and oi.order_id=o.id and si.sku='TY-BMW-F30-F32-MIRROR-CAPS'
      and oi.sku=si.sku and si.product_id=oi.product_id and si.quantity=p_quantity and oi.quantity=p_quantity
      and si.supplier_reference='MR3BF2021' and lower(si.supplier_name) like '%soyintech%') then
  raise exception 'Supplier mapping mismatch';
 end if;
 if p_token_sha256 !~ '^[a-f0-9]{64}$' or not exists(select 1 from public.email_logs
    where order_id=o.id and email_type='supplier_paid_notification' and status='sent'
    and recipient in ('nicy@soyintech.cn','caro@soyintech.cn') and metadata->>'exchange_mode'='csv'
    and metadata->>'order_token_sha256'=p_token_sha256) then
  raise exception 'No confirmed signed CSV export';
 end if;
 select * into previous from public.soyintech_csv_replies where order_id=p_order_id and attachment_sha256=p_attachment_sha256;
 if found then
  return jsonb_build_object('status','duplicate','applied',false,'order_id',o.id,'notify_customer',
   previous.supplier_status='shipped' and o.fulfillment_status::text='shipped'
   and o.tracking_number is not distinct from (previous.reply->>'tracking_number')
   and o.carrier is not distinct from (previous.reply->>'carrier')
   and coalesce(o.tracking_url,'')=coalesce(previous.reply->>'tracking_url',''));
 end if;
 if o.updated_at is distinct from p_order_version or s.updated_at is distinct from p_supplier_version then
  raise exception 'Supplier order changed';
 end if;
 if v_status not in ('accepted','unavailable','shipped') or v_status is null
    or coalesce(p_reply->>'currency','') not in ('USD','EUR') then raise exception 'Invalid supplier reply'; end if;
 if v_status='shipped' then
  if s.status not in ('ordered','ready_to_ship') or o.fulfillment_status::text not in ('processing','shipped')
     or not exists(select 1 from public.soyintech_direct_order_records where order_id=o.id and supplier_order_id=s.id) then
   raise exception 'Shipment was not authorized';
  end if;
  if coalesce(p_reply->>'tracking_number','')='' or length(p_reply->>'tracking_number')>200
    or coalesce(p_reply->>'carrier','')='' or length(p_reply->>'carrier')>200
    or coalesce(p_reply->>'dispatch_date','') !~ '^\d{4}-\d{2}-\d{2}$'
    or coalesce(p_reply->>'tracking_url','')<>'' and (p_reply->>'tracking_url') !~ '^https://[^/@ ]+\.[^/ ]+' then
   raise exception 'Invalid tracking details';
  end if;
  v_dispatch:=(p_reply->>'dispatch_date')::date::timestamptz;
  if v_dispatch>now()+interval '1 day' or v_dispatch<o.created_at::date then raise exception 'Invalid dispatch date'; end if;
  if o.fulfillment_status::text='shipped' then
   if o.tracking_number is distinct from (p_reply->>'tracking_number') or o.carrier is distinct from (p_reply->>'carrier')
      or coalesce(o.tracking_url,'') is distinct from coalesce(p_reply->>'tracking_url','') then
    raise exception 'Conflicting tracking';
   end if;
   insert into public.soyintech_csv_replies(order_id,attachment_sha256,supplier_status,reply) values(o.id,p_attachment_sha256,v_status,p_reply);
   return jsonb_build_object('status','duplicate','applied',false,'notify_customer',true,'order_id',o.id);
  end if;
  update public.orders set fulfillment_status='shipped',carrier=p_reply->>'carrier',tracking_number=p_reply->>'tracking_number',
   tracking_url=nullif(p_reply->>'tracking_url',''),shipped_at=v_dispatch where id=o.id;
  insert into public.order_tracking_events(order_id,event_key,title,description,source,occurred_at)
   values(o.id,'order_shipped','Commande expédiée','Votre colis a été remis au transporteur.','supplier',v_dispatch);
 end if;
 insert into public.soyintech_csv_replies(order_id,attachment_sha256,supplier_status,reply) values(o.id,p_attachment_sha256,v_status,p_reply);
 return jsonb_build_object('status',case when v_status='shipped' then 'shipped' else 'recorded' end,
  'applied',true,'notify_customer',v_status='shipped','order_id',o.id);
end $$;
revoke all on function public.import_soyintech_csv_reply(uuid,timestamptz,timestamptz,text,text,integer,jsonb) from public,anon,authenticated;
grant execute on function public.import_soyintech_csv_reply(uuid,timestamptz,timestamptz,text,text,integer,jsonb) to service_role;
