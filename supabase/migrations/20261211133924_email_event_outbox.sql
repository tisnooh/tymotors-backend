create table public.order_email_events (
  id uuid primary key default gen_random_uuid(),
  order_id uuid not null references public.orders(id) on delete cascade,
  kind text not null check (kind in (
    'order_confirmation', 'payment_confirmed', 'order_processing',
    'order_shipped', 'order_delivered', 'order_cancelled', 'refund_confirmed'
  )),
  amount_cents integer check ((kind = 'refund_confirmed') = (amount_cents is not null) and
    (amount_cents is null or amount_cents > 0)),
  event_key text not null unique,
  recipient text not null,
  is_test boolean not null,
  state text not null default 'pending' check (state in ('pending', 'claimed', 'sent', 'blocked')),
  created_at timestamptz not null default now(),
  next_attempt_at timestamptz not null default now(),
  lease_until timestamptz,
  claim_token uuid,
  attempts integer not null default 0,
  error_code text
);
alter table public.order_email_events enable row level security;
revoke all on table public.order_email_events from public, anon, authenticated, service_role;
create index order_email_events_order_idx on public.order_email_events (order_id);
create index order_email_events_ready_idx on public.order_email_events (is_test, next_attempt_at, created_at)
  where state in ('pending', 'claimed');

create function private.capture_order_email_events()
returns trigger language plpgsql security definer set search_path = '' as $$
declare
  kinds text[] := array[]::text[];
  event_kind text;
  amount integer;
begin
  if new.sales_channel = 'diagnostic' or nullif(btrim(new.customer_email), '') is null then
    return new;
  end if;
  if new.payment_status = 'paid' and (tg_op = 'INSERT' or old.payment_status <> 'paid') then
    kinds := kinds || array['order_confirmation', 'payment_confirmed'];
  end if;
  if (tg_op = 'INSERT' or old.fulfillment_status is distinct from new.fulfillment_status) then
    case new.fulfillment_status::text
      when 'processing' then kinds := array_append(kinds, 'order_processing');
      when 'shipped' then kinds := array_append(kinds, 'order_shipped');
      when 'delivered' then kinds := array_append(kinds, 'order_delivered');
      when 'cancelled' then kinds := array_append(kinds, 'order_cancelled');
      else null;
    end case;
  end if;
  if coalesce(new.refunded_amount_cents, 0) > coalesce(old.refunded_amount_cents, 0) then
    kinds := array_append(kinds, 'refund_confirmed');
  end if;
  foreach event_kind in array kinds loop
    amount := case when event_kind = 'refund_confirmed' then new.refunded_amount_cents end;
    insert into public.order_email_events (order_id, kind, amount_cents, event_key, recipient, is_test, next_attempt_at)
    values (new.id, event_kind, amount,
      'order:' || new.id || ':' || event_kind || ':' || coalesce(amount::text, 'once'),
      lower(btrim(new.customer_email)), new.is_test, now() + interval '30 seconds')
    on conflict (event_key) do nothing;
  end loop;
  return new;
end;
$$;
revoke all on function private.capture_order_email_events() from public, anon, authenticated, service_role;
create trigger orders_capture_email_events
after insert or update of payment_status, fulfillment_status, refunded_amount_cents on public.orders
for each row execute function private.capture_order_email_events();

create function public.claim_order_email_events(p_limit integer, p_test_mode boolean, p_test_recipients text[])
returns setof public.order_email_events language sql security definer set search_path = '' as $$
  with eligible as (
    select e.id
    from public.order_email_events e
    join public.orders o on o.id = e.order_id
    where e.next_attempt_at <= now()
      and (e.state = 'pending' or (e.state = 'claimed' and e.lease_until <= now()))
      and o.sales_channel is distinct from 'diagnostic'
      and e.recipient = lower(btrim(o.customer_email))
      and e.is_test = o.is_test
      and e.is_test = p_test_mode
      and (not p_test_mode or e.recipient = any(p_test_recipients))
    order by e.created_at, e.id
    limit greatest(0, least(coalesce(p_limit, 0), 50))
    for update of e skip locked
  )
  update public.order_email_events e
  set state = 'claimed', claim_token = gen_random_uuid(), lease_until = now() + interval '10 minutes',
      attempts = e.attempts + 1
  from eligible where e.id = eligible.id
  returning e.*;
$$;
revoke all on function public.claim_order_email_events(integer, boolean, text[]) from public, anon, authenticated;
grant execute on function public.claim_order_email_events(integer, boolean, text[]) to service_role;

create function public.finish_order_email_event(p_event_id uuid, p_claim_token uuid, p_state text, p_error_code text)
returns boolean language sql security definer set search_path = '' as $$
  with completed as (
    update public.order_email_events
    set state = case when p_state = 'pending' and attempts >= 5 then 'blocked' else p_state end,
        error_code = left(p_error_code, 100),
        claim_token = null, lease_until = null,
        next_attempt_at = now() + (least(attempts, 5) * interval '2 minutes')
    where id = p_event_id and state = 'claimed' and claim_token = p_claim_token
      and p_state in ('pending', 'sent', 'blocked')
    returning id
  )
  select exists (select 1 from completed);
$$;
revoke all on function public.finish_order_email_event(uuid, uuid, text, text) from public, anon, authenticated;
grant execute on function public.finish_order_email_event(uuid, uuid, text, text) to service_role;
