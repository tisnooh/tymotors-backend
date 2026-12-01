-- Standard catalogue prices only. No orders, invoices, transactions or cost data are changed.
do $$
declare expected_count integer;
begin
  select count(*) into expected_count
  from public.products p
  join (values
    ('carplay-screen-10',35000),
    ('carplay-screen-12',49000),
    ('dashcam-4k-pro',28000),
    ('reverse-cam-hd',12000)
  ) as expected(slug,old_price) on p.slug=expected.slug
  where p.price_cents in (expected.old_price,expected.old_price-100)
    and p.status='draft' and p.stock=0 and not p.is_verified;
  if expected_count <> 4 then
    raise exception 'Premium pricing: catalogue changed; review the four draft prices before migration';
  end if;
end $$;

update public.products p set price_cents=expected.new_price
from (values
  ('carplay-screen-10',35000,34900),
  ('carplay-screen-12',49000,48900),
  ('dashcam-4k-pro',28000,27900),
  ('reverse-cam-hd',12000,11900)
) as expected(slug,old_price,new_price)
where p.slug=expected.slug and p.price_cents=expected.old_price
  and p.status='draft' and p.stock=0 and not p.is_verified;

alter table public.products add constraint products_premium_standard_price
check (
  (price_cents >= 900 and price_cents % 1000 = 900)
  or (
    status='archived' and (
      (slug='internal-zero-diagnostic' and specs @> '{"internal_diagnostic":true}'::jsonb)
      or (slug='staging-checkout-validation' and specs @> '{"usage":"staging-only"}'::jsonb)
    )
  )
);
