-- NOT APPLIED TO TYMOTORS. Review and test in a dedicated TYMotors test database first.
-- No HTTP inside a trigger. The order and its outbox event commit together.
begin;
create schema if not exists ordersync_private;
revoke all on schema ordersync_private from public, anon, authenticated;
create table ordersync_private.configuration (
  singleton boolean primary key default true check(singleton),
  enabled boolean not null default false,
  environment text not null default 'test' check(environment in ('test','production'))
);
insert into ordersync_private.configuration(singleton) values(true);
create table ordersync_private.outbox (
  id uuid primary key default gen_random_uuid(),
  order_id uuid not null references public.orders(id),
  event_type text not null,
  payload jsonb not null,
  state text not null default 'pending' check(state in ('pending','processing','sent','dead')),
  attempts int not null default 0,
  available_at timestamptz not null default now(),
  lease_until timestamptz,
  lease_token uuid,
  last_error text,
  created_at timestamptz not null default now(),
  sent_at timestamptz,
  unique(order_id,event_type)
);
create index on ordersync_private.outbox(state,available_at);
create table ordersync_private.callback_receipts (
  event_id text primary key,
  payload_hash text not null,
  received_at timestamptz not null default now()
);
create table ordersync_private.callback_cursors (
  order_id uuid primary key references public.orders(id),
  revision bigint not null check(revision>0)
);
alter table ordersync_private.configuration enable row level security;
alter table ordersync_private.outbox enable row level security;
alter table ordersync_private.callback_receipts enable row level security;
alter table ordersync_private.callback_cursors enable row level security;

create function ordersync_private.enqueue_order_event() returns trigger
language plpgsql security definer set search_path = '' as $$
declare cfg ordersync_private.configuration%rowtype; kind text; identity uuid; data jsonb;
begin
  select * into cfg from ordersync_private.configuration where singleton;
  if not found or not cfg.enabled then return new; end if;
  -- Pricing-backend explicitly labels test orders; a live zero-value diagnostic is never fulfillment.
  if new.sales_channel='diagnostic' or new.is_test is distinct from (cfg.environment='test') then return new; end if;
  if new.payment_status = 'paid' and old.payment_status is distinct from new.payment_status then
    kind := 'order.paid';
  elsif new.status::text in ('cancelled','refunded') and old.status is distinct from new.status then
    kind := 'order.cancelled';
  else return new; end if;
  identity := gen_random_uuid();
  data := jsonb_build_object('external_id',new.id::text,'environment',cfg.environment);
  if kind = 'order.paid' then
    data := data || jsonb_build_object(
      'payment_status','paid','payment_reference',new.stripe_payment_intent_id,
      'currency',new.currency,'revenue_minor',new.total_cents,
      'shipping_address',jsonb_strip_nulls(jsonb_build_object(
        'name',coalesce(new.shipping_address->>'recipient_name',new.shipping_address->>'name'),
        'phone',coalesce(new.shipping_address->>'recipient_phone',new.shipping_address->>'phone'),
        'line1',new.shipping_address->>'line1','line2',new.shipping_address->>'line2',
        'city',new.shipping_address->>'city','postal_code',new.shipping_address->>'postal_code',
        'country',new.shipping_address->>'country','state',new.shipping_address->>'state')),
      'metadata',jsonb_build_object('source','tymotors','order_number',new.order_number,
         'requires_compatibility_review',new.requires_compatibility_review),
      'items',(select coalesce(jsonb_agg(jsonb_build_object('sku',i.sku,'title',i.product_name,
        'quantity',i.quantity,'unit_price_minor',i.unit_amount_cents)), '[]'::jsonb)
        from public.order_items i where i.order_id=new.id));
  else data := data || jsonb_build_object('reason',new.status::text); end if;
  insert into ordersync_private.outbox(id,order_id,event_type,payload)
  values(identity,new.id,kind,jsonb_build_object('event_id',identity::text,'type',kind,'data',data))
  on conflict(order_id,event_type) do nothing;
  return new;
end $$;
revoke all on function ordersync_private.enqueue_order_event() from public,anon,authenticated;
create trigger ordersync_paid_outbox after update of payment_status,status on public.orders
for each row execute function ordersync_private.enqueue_order_event();

create function public.ordersync_claim_events(p_limit int default 20)
returns table(id uuid,payload jsonb,lease_token uuid)
language sql security definer set search_path = '' as $$
  with exhausted as (
    update ordersync_private.outbox set state='dead',lease_until=null,lease_token=null,
      last_error='LeaseExpiredAfterMaximumAttempts'
    where state='processing' and lease_until<now() and attempts>=12 returning id
  ), selected as (
    select o.id from ordersync_private.outbox o
    where ((o.state='pending' and o.available_at<=now()) or
           (o.state='processing' and o.lease_until<now())) and o.attempts<12
    order by o.created_at for update skip locked limit least(greatest(p_limit,1),20)
  )
  update ordersync_private.outbox o set state='processing',attempts=o.attempts+1,
    lease_until=now()+interval '10 minutes',lease_token=gen_random_uuid()
  from selected s where o.id=s.id returning o.id,o.payload,o.lease_token;
$$;
create function public.ordersync_settle_event(p_id uuid,p_lease uuid,p_success boolean,p_error text default null)
returns boolean language plpgsql security definer set search_path = '' as $$
begin
  update ordersync_private.outbox set
    state=case when p_success then 'sent' when attempts>=12 then 'dead' else 'pending' end,
    available_at=now()+make_interval(secs=>least(3600,power(2,attempts)::int*10)),
    last_error=case when p_success then null else left(p_error,100) end,
    sent_at=case when p_success then now() else null end,lease_until=null,lease_token=null
  where id=p_id and lease_token=p_lease and state='processing' and lease_until>=now();
  return found;
end $$;

-- Called ONLY after adapter.verify_callback on raw request bytes. Callback cannot alter payment.
create function public.ordersync_apply_callback(p_event jsonb,p_payload_hash text)
returns text language plpgsql security definer set search_path = '' as $$
declare cfg ordersync_private.configuration%rowtype; current_order public.orders%rowtype;
  previous_hash text; target text; reference uuid; eventid text; incoming_revision bigint; last_revision bigint;
begin
  select * into cfg from ordersync_private.configuration where singleton;
  if not found or not cfg.enabled or p_event->'data'->>'environment' <> cfg.environment then
    raise exception 'ordersync environment disabled or mismatched'; end if;
  if p_event->>'type' not in ('shipment.updated','order.status_changed') then
    raise exception 'unsupported event'; end if;
  eventid:=p_event->>'event_id'; reference:=(p_event->'data'->>'external_id')::uuid;
  if eventid is null or length(eventid)>200 or p_payload_hash is null then raise exception 'invalid event'; end if;
  select * into current_order from public.orders where id=reference for update;
  if not found then raise exception 'unknown order'; end if;
  if current_order.sales_channel='diagnostic' or current_order.is_test is distinct from (cfg.environment='test') then
    raise exception 'order environment mismatch'; end if;
  select payload_hash into previous_hash from ordersync_private.callback_receipts where event_id=eventid;
  if found then
    if previous_hash<>p_payload_hash then raise exception 'duplicate payload conflict'; end if;
    return 'duplicate';
  end if;
  target:=p_event->'data'->>'status';
  if target not in ('accepted','available','preparing','shipped','delivered','cancelled','issue','rejected','return_requested') then
    raise exception 'unsupported status'; end if;
  if coalesce(p_event->'data'->>'revision','') !~ '^[0-9]{1,19}$' then raise exception 'invalid revision'; end if;
  incoming_revision:=(p_event->'data'->>'revision')::bigint;
  if incoming_revision<=0 then raise exception 'invalid revision'; end if;
  select revision into last_revision from ordersync_private.callback_cursors where order_id=reference;
  if last_revision is not null and incoming_revision<=last_revision then
    insert into ordersync_private.callback_receipts values(eventid,p_payload_hash,now());
    return 'ignored_stale';
  end if;
  insert into ordersync_private.callback_cursors values(reference,incoming_revision)
    on conflict(order_id) do update set revision=excluded.revision;
  -- A return notification is logistics information, never a refund or fulfillment rollback.
  if target='return_requested' then
    insert into ordersync_private.callback_receipts values(eventid,p_payload_hash,now());
    return 'acknowledged_noop';
  end if;
  if current_order.payment_status<>'paid' and target<>'cancelled' then raise exception 'order not paid'; end if;
  -- Keep terminal state, do not roll delivered/shipped back due to delayed callbacks.
  if current_order.fulfillment_status::text='delivered' or
     (current_order.fulfillment_status::text='shipped' and target not in ('delivered','issue')) or
     (current_order.fulfillment_status::text='cancelled' and target<>'cancelled') then
    insert into ordersync_private.callback_receipts values(eventid,p_payload_hash,now());
    return 'ignored_stale';
  end if;
  if target='shipped' and (coalesce(p_event->'data'->>'tracking_number','')='' or
      coalesce(p_event->'data'->>'carrier','')='') then raise exception 'missing tracking'; end if;
  update public.orders set fulfillment_status=(case
    when target in ('accepted','available','preparing') then 'processing'
    when target in ('issue','rejected') then 'requires_review' else target end)::public.fulfillment_status,
    tracking_number=case when target='shipped' then p_event->'data'->>'tracking_number' else tracking_number end,
    carrier=case when target='shipped' then p_event->'data'->>'carrier' else carrier end,
    shipped_at=case when target='shipped' then coalesce(shipped_at,now()) else shipped_at end
  where id=reference;
  insert into ordersync_private.callback_receipts values(eventid,p_payload_hash,now());
  return 'applied';
end $$;
revoke all on function public.ordersync_claim_events(int) from public,anon,authenticated;
revoke all on function public.ordersync_settle_event(uuid,uuid,boolean,text) from public,anon,authenticated;
revoke all on function public.ordersync_apply_callback(jsonb,text) from public,anon,authenticated;
grant execute on function public.ordersync_claim_events(int) to service_role;
grant execute on function public.ordersync_settle_event(uuid,uuid,boolean,text) to service_role;
grant execute on function public.ordersync_apply_callback(jsonb,text) to service_role;
commit;
