alter table public.email_logs drop constraint email_logs_email_type_check;
alter table public.email_logs add constraint email_logs_email_type_check check (email_type in (
 'account_confirmation','welcome','password_reset','email_change','newsletter_confirmation',
 'order_confirmation','payment_confirmed','order_processing','order_shipped','order_delivered',
 'order_cancelled','refund_confirmed','withdrawal_received','supplier_paid_notification',
 'support_received','support_operator','support_reply','newsletter_campaign','abandoned_cart','invoice_available'
));

create table public.support_email_replies (
 id uuid primary key,
 contact_message_id uuid not null references public.contact_messages(id),
 actor_id uuid not null references public.profiles(id),
 message text not null check(length(message) between 1 and 10000),
 created_at timestamptz not null default now()
);
alter table public.support_email_replies enable row level security;
revoke all on public.support_email_replies from public,anon,authenticated;
grant select,insert on public.support_email_replies to service_role;

create function private.touch_cart_for_email() returns trigger
language plpgsql security invoker set search_path='' as $$
begin
 if TG_OP <> 'DELETE' then
  update public.carts set updated_at=clock_timestamp() where id=new.cart_id;
 end if;
 if TG_OP='DELETE' or TG_OP='UPDATE' and old.cart_id is distinct from new.cart_id then
  update public.carts set updated_at=clock_timestamp() where id=old.cart_id;
 end if;
 return null;
end $$;
revoke all on function private.touch_cart_for_email() from public,anon,authenticated;
create trigger cart_email_activity after insert or update or delete on public.cart_items
for each row execute function private.touch_cart_for_email();
